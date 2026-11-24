import json
import logging
import re
import shutil
import traceback
from pathlib import Path
from datetime import datetime
from typing import Any, List

import numpy as np
import pandas as pd
import slicer
import vtk

from commons.pore_networks.functions_extract import _get_paired_throats_table, calculateTransformNodeFromVolume
from commons.pore_networks.processing.two_phase.two_phase_simulation import TwoPhaseSimulation
from commons.pore_networks.simulation_parameters_node import dict_to_parameter_node, TWO_PHASE_SIMULATION_TYPE
from commons.remote import errors
from commons.remote import utils as slurm_utils
from commons.remote.constants import (
    JOB_EVENT_CANCEL,
    JOB_EVENT_COLLECT,
    JOB_EVENT_DEPLOY,
    JOB_EVENT_DISCONNECTED,
    JOB_EVENT_PROGRESS,
    JOB_EVENT_START,
    JOB_STATE_COMPLETED,
    JOB_STATE_DEPLOYING,
    JOB_STATE_FAILED,
    JOB_STATE_PENDING,
    JOB_STATE_RUNNING,
)
from commons.remote.jobs import JobManager
from commons.remote.object_transfer import JsonObjectTransfer, PickleObjectTransfer
from commons.remote.utils import argstring, SlurmJobStatusMixin
from commons.slicer.data_utils import dataFrameToTableNode
from commons.slicer_utils import tableNodeToDict
from commons.sys_utils import priority_lock


_1hour = 3600  # seconds


class PoreNetworkSimulationHandler(SlurmJobStatusMixin):
    # Served from files already on this machine: no connection needed (see
    # JobExecutor.process). Collect also builds nodes, so it stays on the UI thread.
    offline_events = frozenset({JOB_EVENT_COLLECT})

    JOB_ID_PATTERN = re.compile("job_id = ([a-zA-Z0-9]+)")

    def __init__(self, pore_table_node_id, params, prefix, simulation_intervals=None, job_dir_name=None) -> None:
        super().__init__(timeout_seconds=_1hour)

        self.pore_table_node_id = pore_table_node_id
        self.params = params
        self.prefix = prefix
        self.job_map = {}  # Maps job_id to simulation interval
        self.simulation_intervals = simulation_intervals  # Optional: specific intervals to run
        self.job_dir_name = job_dir_name  # Store job_dir_name for reuse

        self.job_remote_path = None
        self.job_local_path = None
        self.temp_path = None

        self.last_slurm_out_size = 0

        self.__action_map = {
            JOB_EVENT_DEPLOY: self.deploy,
            JOB_EVENT_DISCONNECTED: self.disconnected,
            JOB_EVENT_START: self.start,
            JOB_EVENT_PROGRESS: self.progress,
            JOB_EVENT_CANCEL: self.cancel,
            JOB_EVENT_COLLECT: self.collect,
        }

    def __call__(self, caller: JobManager, uid: str, action: str, **kwargs):
        try:
            client = kwargs.get("client")
            self.__action_map[action](caller, uid, client)
        except KeyError:
            pass

    def deploy(self, caller: JobManager, uid: str, client: Any = None):
        try:
            # Use provided job_dir_name or generate a new one
            job_executor = caller.jobs[uid]
            storage = job_executor.host.get_storage()
            retried_job = self.job_dir_name is not None
            self.job_dir_name = self.job_dir_name or JobManager.dirname(job_executor)
            self.job_remote_path = storage.remote_dir("geoslicer_jobs") / self.job_dir_name
            self.job_local_path = storage.local_dir("geoslicer_jobs") / self.job_dir_name
            self.temp_path = storage.remote_dir("geoslicer_jobs") / self.job_dir_name / "temp"
            self.params_to_save = self.params.copy()

            # Only create directories and write JSON files if job_dir_name was not provided
            if not retried_job:
                client.run_command(f"mkdir --parents {self.job_remote_path} && chmod -R 777 {self.job_remote_path}")
                client.run_command(f"mkdir {self.job_remote_path}/temp")

                with priority_lock(interval=3600):  # 1 hour, for the largest simulations
                    pore_table_node = slicer.mrmlScene.GetNodeByID(self.pore_table_node_id)
                    pore_network = tableNodeToDict(pore_table_node)
                    throat_table = pore_table_node.GetNodeReference("throat_table")
                    if throat_table is None:
                        # Legacy compatibility. Will be removed in later versions.
                        throat_table = _get_paired_throats_table(pore_table_node)
                        pore_table_node.AddNodeReferenceID("throat_table", throat_table.GetID())
                    throat_network = tableNodeToDict(throat_table)

                with PickleObjectTransfer(self.job_local_path, "pore_network.pkl") as transfer:
                    transfer.save(pore_network)
                with PickleObjectTransfer(self.job_local_path, "throat_network.pkl") as transfer:
                    transfer.save(throat_network)
                with JsonObjectTransfer(self.job_local_path, "two_phase_simulation_params_dict.json") as transfer:
                    transfer.save(self.params_to_save)

            self.cli_params = {
                "model": "TwoPhaseSensibilityTest",
                "cwd": str(self.job_remote_path),
                "tempDir": str(self.temp_path),
            }

            caller.set_state(uid, JOB_STATE_DEPLOYING, 10, message="Configuration done. Starting job deployment.")
            caller.schedule(uid, JOB_EVENT_START)
        except errors.ChannelError as e:
            # The host dropped us mid-deploy: nothing is known about the
            # processing, so this must not become a terminal FAILED. Hand it to
            # the reconnection backoff, which flags NOT CONNECTED and retries.
            self.disconnected(caller, uid, client, error=e)
        except Exception:
            traceback.print_exc()
            caller.set_state(
                uid,
                JOB_STATE_FAILED,
                100,
                message="Failed to deploy job.",
                end_time=datetime.now().timestamp(),
            )
            caller.persist(uid)

    def start(self, caller: JobManager, uid: str, client: Any = None):
        ts_start = datetime.now().timestamp()
        try:
            storage = caller.jobs[uid].host.get_storage()
            if self.simulation_intervals:
                intervals = self.simulation_intervals
            else:
                n_sims = self.get_number_of_simulations()
                n_jobs = self.params["n_jobs"]
                n_jobs = max(1, min(n_jobs, n_sims))
                simulations_per_job = n_sims // n_jobs
                remainder = n_sims % n_jobs
                intervals = [
                    {
                        "start_sim": i * simulations_per_job + min(i, remainder),
                        "end_sim": (i + 1) * simulations_per_job + min(i + 1, remainder) - 1,
                    }
                    for i in range(n_jobs)
                ]

            self.job_map = {}
            for interval in intervals:
                start_sim = interval["start_sim"]
                end_sim = interval["end_sim"]
                cli_params = self.cli_params.copy()
                cli_params["simInterval"] = f"{start_sim}:{end_sim}"

                script = " ".join(["PoreNetworkSimulationCLI.PoreNetworkSimulationCLI", argstring(cli_params)])
                host = caller.jobs[uid].host
                remote_version = host.get_remote_version()
                main_cmd = slurm_utils.get_python_cmd(
                    cli_cmd_list=[script],
                    remote_version=remote_version,
                    containers_root=storage.remote_path("geoslicer_containers"),
                )
                full_cmd = slurm_utils.get_job_cmd(caller, uid, main_cmd, self.job_remote_path)

                output = client.run_command(full_cmd, verbose=True)

                match = self.JOB_ID_PATTERN.search(output["stdout"])
                if not match:
                    caller.set_state(
                        uid,
                        JOB_STATE_FAILED,
                        100,
                        message=f"Failed to match job id for interval [{start_sim}, {end_sim}]",
                    )
                    # Not persisted: no slurm job was created, so there is nothing
                    # to follow across a restart. Writing it would bring the entry
                    # back as a terminal FAILED with no job ids, which is how these
                    # rows became unmanageable. The other handlers already return
                    # here without persisting.
                    return
                job_id = match.group(1)
                self.slurm_job_ids.append(job_id)
                self.job_map[job_id] = {"start_sim": start_sim, "end_sim": end_sim}

            details = {
                "pore_table_node_id": self.pore_table_node_id,
                "params": self.params_to_save,
                "prefix": self.prefix,
                "job_remote_path": str(self.job_remote_path),
                "job_local_path": str(self.job_local_path),
                "slurm_job_ids": self.slurm_job_ids,
                "job_map": {job_id: self.job_map[job_id] for job_id in self.slurm_job_ids},
                "n_sims": self.get_number_of_simulations(),
                "n_jobs": len(self.slurm_job_ids),
                "command": full_cmd,
                "cli_params": self.cli_params,
            }
            caller.set_state(
                uid,
                JOB_STATE_PENDING,
                10,
                message=f"{len(self.slurm_job_ids)} jobs submitted for simulation intervals.",
                start_time=ts_start,
                details=details,
            )
            caller.persist(uid)
            caller.schedule(uid, JOB_EVENT_PROGRESS)
        except errors.ChannelError as e:
            # The host dropped us mid-submission: nothing is known about the
            # processing, so this must not become a terminal FAILED. Hand it to
            # the reconnection backoff, which flags NOT CONNECTED and retries.
            self.disconnected(caller, uid, client, error=e)
        except Exception:
            traceback.print_exc()
            caller.set_state(
                uid,
                JOB_STATE_FAILED,
                100,
                start_time=ts_start,
                end_time=datetime.now().timestamp(),
                message="Execution failed to start jobs on cluster.",
            )
            caller.persist(uid)

    def _post_status_update(self, caller: JobManager, uid: str, client: Any, jobstatus: List[dict]):
        try:
            # Gather latest progress for each job
            successful_job_ids = []
            total_progress = 0
            count = 0
            job_progress_map = {}
            for job_id in self.slurm_job_ids:
                slurm_out = self.job_local_path / f"slurm-{job_id}.out"
                progress_pct = self.read_last_progress(slurm_out)
                job_progress_map[job_id] = progress_pct
                if progress_pct == 100:
                    successful_job_ids.append(job_id)
                total_progress += progress_pct
                count += 1

            # Only consider completion when Slurm reports all jobs are done
            if slurm_utils.all_done(jobstatus):
                details = {
                    "successful_job_ids": successful_job_ids,
                    "job_progress": job_progress_map,
                    "job_map": self.job_map,
                }
                if len(successful_job_ids) == len(self.slurm_job_ids):
                    # All jobs succeeded
                    caller.set_state(
                        uid,
                        JOB_STATE_COMPLETED,
                        100,
                        message=f"All {len(successful_job_ids)} job(s) reached 100%.",
                        end_time=datetime.now().timestamp(),
                        details=details,
                    )
                elif len(successful_job_ids) == 0:
                    # All jobs failed
                    failed_job_ids = self.slurm_job_ids
                    failed_str = ", ".join(failed_job_ids)
                    caller.set_state(
                        uid,
                        JOB_STATE_FAILED,
                        100,
                        message=f"All {len(self.slurm_job_ids)} jobs failed. Failed jobs: {failed_str}.",
                        end_time=datetime.now().timestamp(),
                        details=details,
                    )
                else:
                    # Some jobs failed, but mark as COMPLETED to allow collect to handle
                    failed_job_ids = [jid for jid in self.slurm_job_ids if jid not in successful_job_ids]
                    failed_str = ", ".join(failed_job_ids)
                    caller.set_state(
                        uid,
                        JOB_STATE_COMPLETED,
                        100,
                        message=f"Only {len(successful_job_ids)} out of {len(self.slurm_job_ids)} jobs completed successfully. Failed jobs: {failed_str}.",
                        end_time=datetime.now().timestamp(),
                        details=details,
                    )
                caller.persist(uid)
                return
            elif slurm_utils.any_running(jobstatus):
                # Not all done yet -> report aggregated running progress and reschedule
                avg_progress = max(total_progress / count, 10) if count > 0 else 10
                caller.set_state(uid, JOB_STATE_RUNNING, avg_progress)
                caller.schedule(uid, JOB_EVENT_PROGRESS)
            else:
                caller.set_state(uid, JOB_STATE_PENDING, 10)
                caller.schedule(uid, JOB_EVENT_PROGRESS)
        except errors.ChannelError:
            # Let it out to SlurmJobStatusMixin.progress, whose own handler
            # routes it to disconnected(). Catching it here is what used to
            # turn a dropped connection into a terminal FAILED, defeating the
            # reconnection backoff that already exists one frame up.
            raise
        except Exception as e:
            traceback.print_exc()
            caller.set_state(
                uid,
                JOB_STATE_FAILED,
                100,
                message=f"Exception in progress: {repr(e)}",
                end_time=datetime.now().timestamp(),
            )
            caller.persist(uid)

    def read_last_progress(self, slurm_out_file_path):
        last_progress = 0.1
        try:
            with slurm_out_file_path.open("r") as f:
                for line in f:
                    match = re.search(r"<filter-progress>(0(?:\.\d+)?|1(?:\.0+)?)</filter-progress>", line)
                    if match:
                        last_progress = float(match.group(1))
        except FileNotFoundError:
            return 10
        except Exception:
            logging.exception(f"Error reading slurm out file {slurm_out_file_path}")
            return 10
        return last_progress * 100

    def cancel(self, caller: JobManager, uid: str, client: Any = None):
        try:
            self.cleanup(caller, uid, client)
        except Exception:
            traceback.print_exc()

    def cleanup(self, caller: JobManager, uid: str, client: Any = None):
        if self.slurm_job_ids:
            job_list = ",".join(self.slurm_job_ids)
            try:
                output = client.run_command(f"scancel {job_list}")
                if len(output["stderr"]) > 0:
                    raise Exception(output["stderr"])
            except Exception:
                traceback.print_exc()
        try:
            caller.remove(uid)
            client.run_command(f"rm -rf {self.job_remote_path}")
        except Exception:
            local_path = self.job_local_path
            if local_path.exists():
                shutil.rmtree(local_path, ignore_errors=True)

    def collect(self, caller: JobManager, uid: str, client: Any = None):
        details = caller.jobs[uid].details
        successful_job_ids = details.get("successful_job_ids", [])
        n_total = details.get("n_jobs", len(self.slurm_job_ids))

        if caller.jobs[uid].status == JOB_STATE_COMPLETED and len(successful_job_ids) < n_total:
            failed_job_ids = [jid for jid in details["slurm_job_ids"] if jid not in successful_job_ids]
            failed_intervals = [details["job_map"][jid] for jid in failed_job_ids]
            failed_str = ", ".join(failed_job_ids)
            message = f"Only {len(successful_job_ids)} out of {n_total} jobs completed successfully. Failed jobs: {failed_str}.\n\nDo you want to start a new job to retry the failed simulation intervals?"
            if slicer.util.confirmYesNoDisplay(message):
                # Create a new job for failed intervals, reusing the same job_dir_name
                new_handler = PoreNetworkSimulationHandler(
                    pore_table_node_id=self.pore_table_node_id,
                    params=self.params.copy(),
                    prefix=f"{self.prefix}_retry",
                    simulation_intervals=failed_intervals,
                    job_dir_name=self.job_dir_name,  # Reuse the original job_dir_name
                )
                job_name = f"PNM Two-phase: {self.prefix}_retry"
                slicer.modules.RemoteServiceInstance.cli.run(
                    new_handler, name=job_name, job_type="pnmsimulation", polling_enabled=True
                )
                return  # Do not collect yet

        # Check if krelResults files exist before proceeding
        krel_files = list(self.job_local_path.glob("krelResults*"))
        if not krel_files:
            slicer.util.infoDisplay("No results yet to be collected. Wait some more time before trying again.")
            return

        # Proceed with collecting results if all jobs succeeded or user declined retry
        pore_table_node = slicer.mrmlScene.GetNodeByID(self.pore_table_node_id)
        shn = slicer.mrmlScene.GetSubjectHierarchyNode()
        if pore_table_node:
            item_tree_id = shn.GetItemByDataNode(pore_table_node)
            parent_item_id = shn.GetItemParent(shn.GetItemParent(item_tree_id))
        else:
            parent_item_id = shn.GetSceneItemID()
        destination_dir = shn.CreateFolderItem(parent_item_id, f"{self.prefix}_Two_Phase_PN_Simulation")
        shn.SetItemExpanded(destination_dir, False)

        # Reload updated params
        with (self.job_local_path / "two_phase_simulation_params_dict.json").open("r") as file:
            params = json.load(file)
        dict_to_parameter_node(params, destination_dir, node_type=TWO_PHASE_SIMULATION_TYPE)

        collect_two_phase_simulation(
            self.job_local_path, destination_dir, self.prefix, pore_table_node=pore_table_node, params=params
        )

    def get_number_of_simulations(self):
        return len(TwoPhaseSimulation.get_params_list(TwoPhaseSimulation.expand_params(self.params)))


def _read_polydata(filename):
    reader = vtk.vtkPolyDataReader()
    reader.SetFileName(str(filename))
    reader.Update()
    return reader.GetOutput()


def _create_animation_model_node(
    node_name, polydata, saturation_steps, simulation_id, pore_table_node, cycle_table_node_ids
):
    model_node = slicer.mrmlScene.AddNewNodeByClass("vtkMRMLModelNode", slicer.mrmlScene.GenerateUniqueName(node_name))
    model_node.CreateDefaultDisplayNodes()
    display_node = model_node.GetDisplayNode()
    model_node.SetDisplayVisibility(False)
    display_node.SetScalarVisibility(1)
    display_node.SetColor(0.1, 0.1, 0.9)
    display_node.SetAmbient(0.15)
    display_node.SetDiffuse(0.85)

    model_node.SetAndObservePolyData(polydata)
    model_node.SetAttribute("saturation_steps", str(saturation_steps))
    model_node.SetAttribute("data_table_id", json.dumps(cycle_table_node_ids))
    model_node.SetAttribute("simulation_id", str(simulation_id))
    display_node.SetActiveScalarName("saturation_0")

    if pore_table_node:
        transform_node = calculateTransformNodeFromVolume(pore_table_node)
        model_node.SetAndObserveTransformNodeID(transform_node.GetID())
        model_node.HardenTransform()
        slicer.mrmlScene.RemoveNode(transform_node)

    return model_node


def _cycle_node_index(path):
    match = re.search(r"(\d+)$", path.stem)
    return int(match.group(1)) if match else -1


def create_animation_nodes(source_path, root_dir, prefix, pore_table_node, cycle_table_node_ids, saturation_steps_list):
    temp_dir = Path(source_path) / "temp"
    if not temp_dir.is_dir() or not saturation_steps_list:
        return

    vtk_files = sorted((f for f in temp_dir.iterdir() if f.is_file()), key=_cycle_node_index)
    if not vtk_files:
        return

    shn = slicer.mrmlScene.GetSubjectHierarchyNode()
    animation_dir = shn.CreateFolderItem(root_dir, "Animation")
    shn.SetItemExpanded(animation_dir, False)

    for i, file in enumerate(vtk_files):
        if i >= len(saturation_steps_list):
            break
        polydata = _read_polydata(file)
        model_node = _create_animation_model_node(
            f"{prefix}_{file.stem}", polydata, saturation_steps_list[i], i, pore_table_node, cycle_table_node_ids
        )
        shn.CreateItem(animation_dir, model_node)


def collect_two_phase_simulation(source_path, destination_folder_item, prefix, pore_table_node=None, params=None):
    shn = slicer.mrmlScene.GetSubjectHierarchyNode()
    root_dir = shn.CreateFolderItem(destination_folder_item, f"{prefix}_Two_Phase_PN_Simulation")
    table_dir = shn.CreateFolderItem(root_dir, "Tables")
    shn.SetItemExpanded(table_dir, False)

    def load_krel_df():
        pattern = "krelResults*"
        files = list(source_path.glob(pattern))
        if not files:
            raise FileNotFoundError(f"No files found matching pattern: {pattern}")
        dataframes = [pd.read_pickle(str(f)) for f in sorted(files)]
        return pd.concat(dataframes, ignore_index=True)

    def aggregate_krel_cycle_dfs(dataframes):
        base_df = dataframes[0][["cycle", "Sw"]].copy()

        group_columns = []  # Store the new globally reindexed group columns
        index_counter = 0

        renamed_dfs = []

        for df in dataframes:
            # Drop _middle columns
            df = df[[col for col in df.columns if not col.endswith("_middle")]]

            group_prefixes = ["cycle_", "Pc_", "Krw_", "Kro_"]
            has_ri = any(col.startswith("RI_") for col in df.columns)
            if has_ri:
                group_prefixes.append("RI_")

            # Detect the per-group columns by their suffix index
            group_indices = sorted(
                set(
                    int(col.split("_")[-1])
                    for col in df.columns
                    if any(col.startswith(prefix) for prefix in group_prefixes)
                )
            )

            renamed = {}
            for group_idx in group_indices:
                for prefix in group_prefixes:
                    renamed[f"{prefix}{group_idx}"] = f"{prefix}{index_counter}"

                group_columns.append(index_counter)
                index_counter += 1

            renamed_df = df.rename(columns=renamed).drop(columns=["cycle", "Sw"], errors="ignore")
            renamed_dfs.append(renamed_df)

        # Concatenate horizontally
        result_df = pd.concat([base_df] + renamed_dfs, axis=1)

        # Sanity check: no duplicate columns
        duplicates = result_df.columns[result_df.columns.duplicated()].tolist()
        assert not duplicates, f"Duplicate columns detected: {duplicates}"

        # Compute _middle columns
        pc_cols = [f"Pc_{i}" for i in group_columns]
        krw_cols = [f"Krw_{i}" for i in group_columns]
        kro_cols = [f"Kro_{i}" for i in group_columns]

        result_df["Pc_middle"] = result_df[pc_cols].mean(axis=1)
        result_df["Krw_middle"] = result_df[krw_cols].mean(axis=1)
        result_df["Kro_middle"] = result_df[kro_cols].mean(axis=1)

        ri_cols = [f"RI_{i}" for i in group_columns if f"RI_{i}" in result_df.columns]
        if ri_cols:
            result_df["RI_middle"] = result_df[ri_cols].mean(axis=1)

        # Cast to float32 (except 'cycle' and 'Sw')
        float_cols = [col for col in result_df.columns if col not in ["cycle", "Sw"]]
        result_df[float_cols] = result_df[float_cols].values.astype(np.float32)

        return result_df

    # Aggregate krel dfs
    krel_df = load_krel_df()
    krel_table_node = dataFrameToTableNode(krel_df)
    krel_table_node.SetName(slicer.mrmlScene.GenerateUniqueName(f"{prefix}_Krel_results"))
    krel_table_node.SetAttribute("table_type", "krel_simulation_results")
    shn.CreateItem(root_dir, krel_table_node)

    # Aggregate krel cycle dfs
    cycle_table_node_ids = []
    for cycle in range(1, 4):
        pattern = f"krelCycle{cycle}*"
        files = list(source_path.glob(pattern))
        if not files:
            raise FileNotFoundError(f"No files found matching pattern: {pattern}")
        dataframes = [pd.read_pickle(str(f)) for f in sorted(files)]

        # Aggregate horizontally with reindexing and middle calculation
        cycle_df = aggregate_krel_cycle_dfs(dataframes)
        cycle_table_node = dataFrameToTableNode(cycle_df)
        cycle_table_node.SetName(slicer.mrmlScene.GenerateUniqueName(f"{prefix}_krel_table_cycle{cycle}"))
        cycle_table_node.SetAttribute("table_type", "relative_permeability")
        krel_table_node.SetAttribute(f"cycle_table_{cycle}_id", cycle_table_node.GetID())
        cycle_table_node_ids.append(cycle_table_node.GetID())
        shn.CreateItem(table_dir, cycle_table_node)

    if params and "saturation_steps" in params:
        create_animation_nodes(
            source_path, root_dir, prefix, pore_table_node, cycle_table_node_ids, params["saturation_steps"]
        )
