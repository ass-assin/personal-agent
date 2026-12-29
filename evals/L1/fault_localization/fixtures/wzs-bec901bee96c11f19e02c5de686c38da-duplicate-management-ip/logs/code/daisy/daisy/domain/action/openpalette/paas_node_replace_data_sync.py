# coding=utf-8
import json
import os
import copy
import webob
import datetime
from oslo_log import log as logging
from daisy.common import exception
from daisy.db.sqlalchemy import api as db_api
from daisy.db.sqlalchemy import models
from daisy.api import common as api_cmn
from daisy.api.v1 import hosts as hosts_v1
from paas_lcm.api.silence_install import SilenceInstallController
from paas_lcm.common import constant
from paas_lcm.common import utils
from paas_lcm.infra.repo.host_repo import HOST_REPO
from paas_lcm.api.backends.network_common import NetworkCommon
from paas_lcm.infra.client.assemblerclient import get_assembler_client
from paas_lcm.domain.action.switch_to_scenario_2 import common as switch_6to2_common
from paas_lcm.domain.action.switch_to_scenario_2.backup_and_restore \
    import backup, recover
from paas_lcm.infra.repo.version_repo import VERSION_REPO

LOG = logging.getLogger(__name__)

SYNC_LOCATION_HEAD = "head"
SYNC_LOCATION_TAIL = "tail"
COMPUTER_NODE_TYPE = "Minion"
CONTROLLER_NODE_TYPE = "PaaSController"
DEFAULT_CONTROL_GROUP_NODE_TYPE = "caisson_node"
GENERAL_NEED_TO_SYNC_TARGET_NAME: list[str] = []
GENERAL_TARGET_STATUS_SYNC_MEET_CONDITION = ["complete", "active"]
GENERAL_TARGET_STATUS_COLUMN_FILTER = [
    "deleted",
    "created_at",
    "updated_at",
    "last_status",
    "deleted_at",
]

ROOT_LV_SIZE_FOR_3_BM = 20480


class SyncDaisyDataBaseAction(object):
    def __init__(self, workflow_context, infranw_mode=""):
        self.workflow_context = workflow_context
        self.req_context = workflow_context.req_context
        self.new_heteroid_template = workflow_context.extra_info.get(
            'new_heteroid_template', {})
        self.new_nics_in_template = \
            [nic_mapping["nic_name_new_server"]
             for nic_mapping in
             self.new_heteroid_template.get("heteroid_nic_mappings", [])]
        self.old_nics_in_template = \
            [nic_mapping["nic_name_old_server"]
             for nic_mapping in
             self.new_heteroid_template.get("heteroid_nic_mappings", [])]
        self.req = webob.Request.blank("/")
        self.req.context = self.req_context
        self.host_id = ""
        self.fault_host_id = ""
        self.cluster_id = ""
        self.node_type = ""
        self.scenario_id = ""
        self.infranw_mode = infranw_mode
        self.is_bm = ""
        self.hosts = []
        self.ctrl_versions = self.workflow_context.cluster.get('ctrl_host_version')
        self.sic = SilenceInstallController()
        self.__initialize_vars()

    def __initialize_vars(self):
        self.scenario_id = self.workflow_context.global_config.get(
            "tcf_scenario_id"
        )
        if not self.scenario_id:
            err = "the scenario id cannot be found"
            raise Exception(err)
        self.cluster_id = self.workflow_context.extra_info.get("cluster_id")
        if not self.cluster_id:
            err = "the cluster id cannot be found"
            raise Exception(err)
        self.is_bm = self.workflow_context.extra_info.get("is_bm")
        if self.is_bm is None and self.scenario_id == "3":
            err = "the is_bm result cannot be found"
            raise Exception(err)
        self.host_id = self.workflow_context.extra_info.get("host_id")
        if not self.host_id:
            err = "the host id of the new node cannot be found"
            raise Exception(err)
        self.fault_host_id = self.workflow_context.extra_info.get(
            "fault_host_id"
        )
        if not self.fault_host_id:
            err = "the host id of the fault node cannot be found"
            raise Exception(err)
        self.hosts = self.workflow_context.hosts
        self.is_new_fusionized_tcf = self.workflow_context.extra_info.get(
            "is_new_fusionized_tcf", False
        )
        self.workflow_context.update_progress_and_msg(
            0.2, "init synchronization successfully"
        )

    def _get_fault_host_node_type(self):
        node_types = []
        for host in self.hosts:
            if host["id"] == self.fault_host_id:
                node_types = host.get("node_type")
                break
        return node_types

    def clean_6to2_fault_host_data(self, node_types):
        targets = [
            "provider_install", "provider",
            "config_apply_provider_storage",
            "caisson_local_storage"
        ]
        if constant.CAISSON_NODE not in node_types:
            targets.append("common_service")
        target_name_to_id = {
            t: api_cmn.get_target_id(self.req_context, t)
            for t in targets
        }
        for target in targets:
            target_id = target_name_to_id[target]
            db_api.delete_hosts_target_status_by_target_id(
                self.fault_host_id, target_id)
        for target in ['common_service', 'provider']:
            target_id = target_name_to_id.get(target)
            if target_id:
                db_api.delete_host_version_member(
                    self.req_context,
                    {
                        'host_id': self.fault_host_id,
                        'target_name': target
                    }
                )

    def recover_fault_host_scenario_6_data(self, node_types):
        backup_file = os.path.join(backup.BACKUP_DIR, backup.HOST_DATA_BACKUP_FILENAME)
        if not os.path.isfile(backup_file):
            return
        with open(backup_file, 'r') as f:
            hosts_backup_data = json.load(f)

        fault_host = self.get_fault_host()
        backup_host_id = hosts_backup_data['name_to_id'].get(fault_host.name)
        if not backup_host_id:
            LOG.info("the fault host name cannot be found in backup data")
            return
        self.recover_fault_host_target_status(
            fault_host, hosts_backup_data, backup_host_id)
        self.recover_fault_host_versions(fault_host, hosts_backup_data, backup_host_id)

    def get_fault_host(self):
        hosts = HOST_REPO.get_hosts_by_id(self.req_context, [self.fault_host_id])
        if not hosts:
            LOG.error("the fault host cannot be found in repo")
            raise Exception("the fault host cannot be found in repo")
        return hosts[0]

    def recover_fault_host_target_status(
            self, fault_host, hosts_backup_data, backup_host_id):
        target_values = hosts_backup_data['target_status'].get(backup_host_id, [])
        for target_value in target_values:
            target_status = db_api.target_status_get(
                self.req_context,
                {'target_id': target_value["target_id"], 'host_id': fault_host.id})
            if target_status:
                continue
            target_name = target_value["target"]
            db_api.add_target_status(
                self.req_context, target_name, target_name, fault_host.id)

            target_update_value = self.get_target_status_updated_value(target_value)
            target_update_value['host_id'] = fault_host.id
            LOG.info(f'recover fault host({fault_host.id}) '
                     f'target({target_name}) status: {target_update_value}')
            db_api.target_status_update_by_host(
                self.req_context, fault_host.id, target_value["target_id"],
                target_update_value)

    def get_target_status_updated_value(self, target_value):
        return {
            k: v for k, v in target_value.items()
            if k not in ['id', 'created_at', 'updated_at', 'deleted_at']
        }

    def recover_fault_host_versions(
            self, fault_host, hosts_backup_data, backup_host_id):
        hosts_version_data = recover.sort_host_versions_by_updated_at(
            hosts_backup_data["host_version"], [backup_host_id])
        fault_host_versions = hosts_version_data.get(backup_host_id, [])
        already_existed_versions = self.get_host_existed_versions(fault_host)
        for fault_host_version in fault_host_versions:
            LOG.info(f'recover fault host({fault_host.id}) '
                     f'version({fault_host_version})')
            version_id = fault_host_version['version_id']
            patch_id = fault_host_version['patch_id']
            if (version_id, patch_id) in already_existed_versions:
                continue
            db_api.set_host_version(
                self.req_context, fault_host.id, version_id, patch_id=patch_id)

    def get_host_existed_versions(self, host):
        already_existed_versions = set()
        for _, versions in host.get_host_versions().items():
            for v in versions:
                already_existed_versions.add((v['version_id'], v['patch_id']))
        return already_existed_versions

    def preprocess_6to2_fault_host_data(self, node_types):
        if self.scenario_id == "2":
            self.clean_6to2_fault_host_data(node_types)
        else:
            self.recover_fault_host_scenario_6_data(node_types)

    def is_switch_6_to_2(self):
        return switch_6to2_common.is_switch_6_to_2()

    def sync_daisy_date_base(self, sync_location):
        node_types = self._get_fault_host_node_type()
        if not node_types:
            msg = "the fault host cannot be found in workflow context"
            LOG.error(msg)
            raise Exception(msg)
        if self.is_switch_6_to_2():
            self.preprocess_6to2_fault_host_data(node_types)
        LOG.info("current node type: %s" % node_types)
        self.workflow_context.update_progress_and_msg(
            0.3, "get task node type successfully"
        )
        if constant.CAISSON_NODE in node_types:
            self.node_type = CONTROLLER_NODE_TYPE
        else:
            self.node_type = COMPUTER_NODE_TYPE
        LOG.info("sync data as %s node type" % self.node_type)
        self._sync(sync_location)

    def _sync(self, sync_location):
        steps = self.set_sync_steps(sync_location)
        LOG.info(
            "current scenario %s (is_bm: %s) sync steps is: %s"
            % (self.scenario_id, self.is_bm, steps)
        )
        for func in steps:
            func()
        self.workflow_context.update_progress_and_msg(
            1, "sync data successfully"
        )

    def set_sync_steps(self, sync_location):
        if self.scenario_id == "6":
            steps = self._set_6_scenario_sync_steps(sync_location)
        elif self.scenario_id in ["2", "3"]:
            steps = self._set_2_3_scenario_sync_steps(sync_location)
        else:
            LOG.error("unsupported scenario id: %s" % self.scenario_id)
            raise Exception(
                "unsupported scenario id: %s is_bm: %s"
                % (self.scenario_id, self.is_bm)
            )
        self.workflow_context.update_progress_and_msg(
            0.4, "set sync steps successfully"
        )
        return steps

    def _set_2_3_scenario_sync_steps(self, sync_location):
        if sync_location == SYNC_LOCATION_HEAD:
            steps = [
                self._sync_before_install_os,
                self._supplement_missing_data,
            ]
        else:
            steps = [
                self.sync_nic_names_for_new_host,
                self._sync_target_status,
                self._sync_host_to_hosts_config,
                self._sync_calla,
                self._sync_host_ipmi_info_to_confcenter,
            ]
        return steps

    def _get_infranw_mode(self):
        global_config = db_api.global_config_get(self.req.context)
        infranw_mode = global_config.get('config_items', {}).get(
            'infranw_mode', '')
        return infranw_mode

    def _set_6_scenario_sync_steps(self, sync_location):
        infranw_mode = self._get_infranw_mode()
        base_sync_func = self._sync_before_install_os
        if infranw_mode == "overlay":
            base_sync_func = self._overlay6_sync_before_install_os
        if sync_location == SYNC_LOCATION_HEAD:
            steps = [
                base_sync_func,
                self._supplement_missing_data,
            ]
        else:
            steps = [
                self._sync_target_status,
                self._sync_host_to_hosts_config,
                self._sync_calla,
            ]
            if infranw_mode != "overlay":
                steps.insert(0, self.sync_nic_names_for_new_host)
        return steps

    def _get_mapping_nic_name(
            self, designated_nic, nic_name_server_key="nic_name_old_server"):
        heteroid_nic_mappings = self.new_heteroid_template. \
            get("heteroid_nic_mappings", [])
        mapping_key = {
            "nic_name_new_server": "nic_name_old_server",
            "nic_name_old_server": "nic_name_new_server"
        }
        for nic_mapping in heteroid_nic_mappings:
            if nic_mapping[nic_name_server_key] != designated_nic:
                continue
            return nic_mapping[mapping_key[nic_name_server_key]]
        msg = "No matching information was obtained from the " \
              "heterogeneous template data."
        LOG.error(msg)
        raise Exception(msg)

    def _get_nic_info_from_lists_accord_name(self, nic_name, nics_list):
        for nic_info in nics_list:
            if nic_name != nic_info["name"]:
                continue
            return nic_info
        msg = "No matching %s was obtained from the nic list." % nic_name
        LOG.error(msg)
        raise Exception(msg)

    def sync_bond_in_bm(self, host_meta, fault_nic_info):
        new_slaves_list = []
        for fault_slaves in fault_nic_info.get("slaves", []):
            if fault_slaves not in self.old_nics_in_template:
                msg = "no config bond %s slave in template" \
                      % fault_nic_info['name']
                raise Exception(msg)
            new_slaves = self._get_mapping_nic_name(
                fault_slaves)
            new_slaves_list.append(new_slaves)
        fault_nic_info["slaves"] = new_slaves_list
        fault_nic_info["host_id"] = self.host_id
        host_meta['interfaces'].append(fault_nic_info)

    def sync_bond_in_vm(self, host_meta, fault_nic_info):
        fault_nic_info["host_id"] = self.host_id
        host_meta['interfaces'].append(fault_nic_info)

    def _sync_bond_slave_info(self, fault_host_interfaces, host_meta):
        LOG.info("start the synchronization of the bond port "
                 "slave information.")
        sync_bond = self.sync_bond_in_bm if self.is_bm \
            else self.sync_bond_in_vm
        for fault_nic_info in fault_host_interfaces:
            if fault_nic_info['type'] == 'bond':
                sync_bond(host_meta, fault_nic_info)

    def _sync_fault_ether_with_new_info(
            self, fault_host_interfaces, host_meta):
        for new_nic_info in host_meta['interfaces']:
            if new_nic_info["name"] not in self.new_nics_in_template:
                LOG.info("no need sync nic %s info" % new_nic_info["name"])
                continue
            fault_host_nic_name = self._get_mapping_nic_name(
                new_nic_info["name"], "nic_name_new_server")
            fault_nic_info = self._get_nic_info_from_lists_accord_name(
                fault_host_nic_name, fault_host_interfaces)
            new_nic_info.update(
                {
                    "netmask": fault_nic_info["netmask"],
                    "gateway": fault_nic_info["gateway"],
                    "assigned_networks": fault_nic_info[
                        "assigned_networks"],
                    "vswitch_type": fault_nic_info["vswitch_type"],
                    "mode": fault_nic_info["mode"],
                    "vf_num": fault_nic_info["vf_num"],
                }
            )

    def _update_inface_meta(self, new_host_interfaces, fault_host_interfaces,
                            host_meta):
        LOG.info("Start updating the interfaces of the host_meta.")
        host_meta['interfaces'] = self.remove_bond_info(new_host_interfaces)
        self._sync_fault_ether_with_new_info(fault_host_interfaces, host_meta)
        self._sync_bond_slave_info(fault_host_interfaces, host_meta)
        self._remove_time_fields(host_meta['interfaces'])

    def remove_bond_info(self, new_host_interfaces):
        return [nic for nic in new_host_interfaces if nic.get('type') != 'bond']

    def _remove_time_fields(self, interfaces: list[dict]):
        # 时间字段不需要同步，且网口时间字段为字符串在FT中写数据库时报类型不匹配错误
        for nic in interfaces:
            for key in ['created_at', 'updated_at', 'deleted_at']:
                nic.pop(key, None)

    def sync_host_meta_items(self, fault_host_info: dict) -> dict:
        sync_items = ['name', 'root_disk', 'root_user', 'node_type', 'os_installer',
                      'customize_image_partition']
        if self.is_bm:
            sync_items.append('root_pwd')
        # in preset vm scenario,  can't update root_lv_size when os status
        # is active, for it was used to install os.
        if fault_host_info.get('customize_image_partition') and fault_host_info.get('discover_mode') == 'PXE':  # noqa
            sync_items.append('root_lv_size')

        host_meta = {item: fault_host_info.get(item)
                     for item in sync_items}
        return host_meta

    def _set_new_host_version_info(self, fault_host_info: dict) -> None:
        fault_host_version, local_host_version = \
            utils.get_host_versions(self.req_context, self.fault_host_id)
        host_version = utils.get_final_host_version(
            fault_host_version, local_host_version)
        LOG.info("The host_version for replace is %s" % host_version)
        for target, versions in host_version.items():
            if target == 'thirdpkg':
                continue
            if target == constant.TARGET_OS and not self.is_bm:
                self._set_vm_os_version_by_inferred(versions)
                continue
            for version in versions:
                version_entity = VERSION_REPO.get_version_by_id(
                    self.req_context, version['version_id'])
                if version_entity.is_dh_version():
                    continue
                db_api.set_host_version(
                    self.req_context, self.host_id,
                    version['version_id'], version['patch_id'])

    def _set_vm_os_version_by_inferred(self, versions: list[dict]) -> None:
        inferred_os_version = self.workflow_context.extra_info.get(
            "inferred_os_version")
        if not inferred_os_version:
            LOG.info("inferred os version not found, skip set os version")
            return
        try:
            version_entity = VERSION_REPO.get_version_by_name(
                self.req_context, inferred_os_version)
        except exception.NotFound:
            LOG.info("inferred os version %s not exist, skip set os version"
                     % inferred_os_version)
            return

        if any(version['version_name'] == inferred_os_version
               for version in versions):
            self._set_same_node_os_version(versions)
        else:
            self._set_hetero_node_os_version(
                inferred_os_version, version_entity.id)

    def _set_same_node_os_version(self, versions: list[dict]) -> None:
        for version in versions:
            db_api.set_host_version(
                self.req_context, self.host_id,
                version['version_id'], version['patch_id'])

    def _set_hetero_node_os_version(self, inferred_os_version: str,
                                    version_id: str) -> None:
        # 异构节点只设置os系统版本，补丁的匹配、版本设置与安装统一由
        # os_patch_recover.py 处理，避免补丁处理逻辑在多处重复
        LOG.info("set new host %s os version to inferred hetero os version %s"
                 % (self.host_id, inferred_os_version))
        db_api.set_host_version(
            self.req_context, self.host_id, version_id)

    def _update_host_meta(self, interface_update_func):
        def _update():
            try:
                host_obj = hosts_v1.Controller()
                fault_host_info = host_obj.get_host(
                    self.req, self.fault_host_id)['host_meta']
                new_host_info = host_obj.get_host(
                    self.req, self.host_id)['host_meta']

                host_meta = self.sync_host_meta_items(fault_host_info)
                interface_update_func(
                    new_host_info.get('interfaces', []),
                    fault_host_info.get('interfaces', []),
                    host_meta
                )
                LOG.info('update host %s interfaces: %s' %
                         (self.host_id, host_meta.get('interfaces')))
                LOG.info('update host %s customize_image_partition: %s' % (
                    self.host_id, host_meta.get('customize_image_partition')
                ))
                db_api._update_hosts_enhanced_params(self.host_id,
                                                     copy.deepcopy(host_meta))
                host_obj.update_host(self.req, self.host_id, host_meta,
                                     self.build_tcf_scenario_info())
                self._set_new_host_version_info(fault_host_info)
                LOG.info('set new host version successfully.')
            except Exception as e:
                msg = 'update host meta for new host failed: %s, ' \
                      'new host id: %s, fault host id: %s' % \
                      (e, self.host_id, self.fault_host_id)
                LOG.exception(msg)
                raise Exception(msg)
        return _update

    def _overlay6_sync_before_install_os(self):
        self._update_host_meta(self._sync_assigned_networks_for_overlay_6)()

    def _sync_before_install_os(self):
        LOG.info(
            "begin sync before node replace:"
            " host id: %s fault host id : %s"
            % (self.host_id, self.fault_host_id)
        )
        self._update_host_meta(self._update_inface_meta)()

    def build_tcf_scenario_info(self):
        return {
            "tcf_scenario_id": self.scenario_id,
            "is_bm": self.is_bm,
            "is_controller": self.workflow_context.extra_info.get(
                "is_controller"
            ),
        }

    def _supplement_missing_data(self):
        LOG.info(
            "begin supplement missing data before node replace:"
            " host id: %s fault host id : %s"
            % (self.host_id, self.fault_host_id)
        )
        source_host_id = self.fault_host_id
        target_host_id = self.host_id
        table_configs = [{'model': models.HostRole}, {'model': models.LogicalVolume},
                         {'model': models.ClusterHost}, {'model': models.GroupHost}]
        for table_config in table_configs:
            db_api.copy_table_data(table_config, source_host_id, target_host_id)

    def _sync_new_host_nic_name(self, new_host_interfaces):
        for interface in new_host_interfaces:
            if interface['type'] == 'bond':
                if not self.is_bm:
                    continue
                fault_slaves_list = []
                for new_slaves in interface.get("slaves", []):
                    LOG.info("============slave: %s" % new_slaves)
                    fault_slaves = self._get_mapping_nic_name(
                        new_slaves, "nic_name_new_server")
                    fault_slaves_list.append(fault_slaves)
                interface["slaves"] = fault_slaves_list
            else:
                if interface["name"] not in self.new_nics_in_template:
                    continue
                interface["name"] = self._get_mapping_nic_name(
                    interface["name"], "nic_name_new_server")

    def _update_host_nic(self, host_obj, interfaces_info):
        update_interfaces = copy.deepcopy(interfaces_info)
        self._remove_time_fields(update_interfaces)
        update_value = {"id": self.host_id, "interfaces": update_interfaces}
        LOG.info("update interfaces: %s" % update_value)
        host_obj.update_host(self.req, self.host_id, update_value,
                             self.build_tcf_scenario_info())

    def sync_nic_names_for_new_host(self):
        try:
            LOG.info(
                "begin sync host nic name after node replace: "
                "host id: %s fault host id : %s"
                % (self.host_id, self.fault_host_id)
            )
            host_obj = hosts_v1.Controller()
            new_host_interfaces = host_obj.get_host(
                self.req, self.host_id)["host_meta"].get("interfaces", [])
            LOG.info("new node host nic info: %s" % new_host_interfaces)
            self.rename_nic_name(new_host_interfaces)
            self._sync_new_host_nic_name(new_host_interfaces)
            self._update_host_nic(host_obj, new_host_interfaces)
            LOG.info(
                "supplement bond info for new host successfully,"
                " new host id: %s, fault host id: %s"
                % (self.host_id, self.fault_host_id)
            )
        except Exception as e:
            msg = (
                "sync host nic name for new host failed: %s, "
                "new host id: %s, fault host id: %s"
                % (e, self.host_id, self.fault_host_id)
            )
            LOG.exception(msg)
            raise Exception(msg)

    def rename_nic_name(self, new_host_interfaces):
        """
        param: new_host_interfaces
        if new_host_interfaces has eno1,eno2, old has eno1,
        template config eno2->eno1, so need rename new nic name eno1 -> reno1,
        if reno1 is repeated, so rename reno1 -> rreno1 .....
        """
        all_nics = [interface['name'] for interface in new_host_interfaces]
        no_use_new_host_nics = \
            list(set(all_nics) - set(self.new_nics_in_template))

        LOG.info("=========no_use_new_host_nics: %s" % no_use_new_host_nics)

        for interface in new_host_interfaces:
            if interface['name'] not in no_use_new_host_nics:
                continue
            if interface['name'] not in self.old_nics_in_template:
                continue
            new_nic_name = interface['name']
            while True:
                LOG.info("repeated nic name: %s need rename" % new_nic_name)
                new_nic_name = 'r%s' % new_nic_name
                LOG.info("renamed nic name: %s" % new_nic_name)
                if new_nic_name not in self.old_nics_in_template and \
                        new_nic_name not in no_use_new_host_nics:
                    break
            interface['name'] = new_nic_name

    def _build_target_status_complement(self, target_status):
        status = []
        LOG.info("complement target status with {}".format(target_status))
        status.append(target_status)
        api_cmn.set_host_target_status(status, self.req_context)
        LOG.info(
            "add target status with {} successfully".format(target_status)
        )

    def _sync_target_status(self):
        LOG.info(
            "begin sync target status:"
            " host id: %s fault host id : %s"
            % (self.host_id, self.fault_host_id)
        )
        target_config_list = [
            {
                "name": "caisson_config",
                "status": "complete"
            },
            {
                "name": constant.TARGET_PROVIDER,
                "status": "complete"
            }
        ]
        for target_config in target_config_list:
            db_api.sync_single_target_status(target_config, self.fault_host_id,
                                             self.host_id)
            LOG.info(
                "sync target status %s successfully "
                "from fault host id: %s to host id: %s"
                % (target_config.get("name"), self.fault_host_id, self.host_id)
            )

    @staticmethod
    def _sync_calla():
        LOG.info("begin sync calla")
        if not api_cmn.sync_host_to_calla():
            msg = "sync host info to calla failed"
            LOG.exception(msg)
            raise Exception(msg)

    def _find_host_in_confcenter(self, assembler_client, name):
        response = assembler_client.get_cluster_nodes("hostname=%s" % name)
        if response.get('data'):
            index = [{"hostname": name}]
            LOG.info("host found by hostname")
        else:
            LOG.info("host not found by hostname, trying name")
            response = assembler_client.get_cluster_nodes("name=%s" % name)
            if response.get('data'):
                index = [{"name": name}]
                LOG.info("host found by name")
            else:
                msg = ("host %s not found in confcenter by hostname or name, "
                       "cannot update IPMI info" % name)
                LOG.error(msg)
                raise Exception(msg)

        return index

    def _sync_host_ipmi_info_to_confcenter(self) -> None:
        if self.scenario_id != "2" or not self.is_bm:
            LOG.info("skip sync host ipmi info to confcenter, "
                     "only sync for scenario 2 BM")
            return
        host_obj = hosts_v1.Controller()
        new_host_info = host_obj.get_host(self.req, self.host_id)["host_meta"]

        name = new_host_info.get('name', '')
        ipmi_user = new_host_info.get('ipmi_user', '')
        ipmi_addr = new_host_info.get('ipmi_addr', '')

        if not ipmi_addr or not ipmi_user:
            msg = ("ipmi_addr or ipmi_user is empty for host %s, "
                   "cannot update IPMI info" % self.host_id)
            LOG.error(msg)
            raise Exception(msg)

        assembler_client = get_assembler_client()
        index = self._find_host_in_confcenter(assembler_client, name)

        data = {
            "ipmi_user": ipmi_user,
            "ipmi_ip": ipmi_addr
        }

        LOG.info("updating assembler IPMI info for %s: ipmi_user=%s, ipmi_addr=%s"
                 % (name, ipmi_user, ipmi_addr))

        response = assembler_client.update_cluster_nodes(index, data)
        LOG.info("successfully updated assembler host IPMI info: %s" % response)

    def _sync_host_to_hosts_config(self):
        LOG.info("begin to sync new host data to table hosts_config")
        try:
            host_interfaces = []
            interfaces = db_api.get_host_interface(
                self.req_context, self.host_id
            )
            for interface in interfaces:
                if not isinstance(interface, dict):
                    host_interfaces.append(interface.to_dict())
                else:
                    host_interfaces.append(interface)
            for interface in host_interfaces:
                self._format_interface_time(interface)
                vf = interface.get('vf', [])
                if vf:
                    for vf_interface in vf:
                        self._format_interface_time(vf_interface)
            host_config = {
                "host_id": self.host_id,
                "host_interfaces": str(host_interfaces),
            }
            LOG.info("new host config: {}".format(host_config))
            db_api.host_config_add(self.req_context, host_config)
        except Exception as e:
            msg = (
                "failed to sync new host data to table "
                "hosts_config: {}".format(e)
            )
            LOG.exception(msg)
            raise Exception(msg)

    def _sync_assigned_networks_for_overlay_6(self, *args, **kwargs):
        LOG.info('start to sync assigned networks for overlay tcf6')
        host_meta = args[2]
        host_meta.pop('interfaces', None)
        try:
            net_op = NetworkCommon(self.req_context)
            column = 'id,name,node_type,discover_mode,interfaces'
            host = db_api.column_host_get(self.req_context, self.host_id, column)
            LOG.info(f'sync assigned networks host: {host}')
            networks = net_op.get_cluster_networks_detail(
                self.req_context, self.cluster_id)
            LOG.info(f'cluster {self.cluster_id} networks: {networks}')
            net_op.add_ssh_host_to_cluster_and_assigned_network(
                self.req_context, networks, host)
            net_op.auto_assigned_network_for_ssh_host(
                self.req_context, networks, host)
        except Exception as e:
            LOG.exception(
                f'sync assigned networks for overlay tcf6 failed: {e}')
            raise Exception('sync assigned networks for overlay tcf6 failed')

    @staticmethod
    def _format_timestamp(timestamp):
        if isinstance(timestamp, datetime.datetime):
            format_time = timestamp.strftime("%Y-%m-%dT%H:%M:%S.%f")
            return format_time
        else:
            return timestamp

    def _format_interface_time(self, interface):
        create_time = interface.get("created_at", "")
        update_time = interface.get("updated_at", "")
        delete_time = interface.get("deleted_at", "")
        interface["created_at"] = self._format_timestamp(create_time)
        interface["updated_at"] = self._format_timestamp(update_time)
        if delete_time:
            interface["deleted_at"] = self._format_timestamp(delete_time)
