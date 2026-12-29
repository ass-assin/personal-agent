# -*- coding: utf-8 -*-
import ast
import time
import six
import copy
from threading import Thread
from retrying import RetryError, Retrying
from oslo_log import log as logging

import daisy.db.sqlalchemy.api as db_api
from paas_lcm.api.paas_silence_install.overlay2_network \
    import OverlayNetworkDeal
from daisy.api.v2 import ironic_api
from paas_lcm.common import utils, wait, constant
from paas_lcm.api import common as api_cmn
from paas_lcm.api.backends import common as paas_cmn
from paas_lcm.infra.client import tecsclient
from paas_lcm.api import networks
from paas_lcm.infra.client import cosmosclient
from paas_lcm.api.backends.openpalette import common as op_cmn
from paas_lcm.common.exception import DaisyException
from paas_lcm.app import hosts
from paas_lcm.infra.repo.host_repo import HOST_REPO
from paas_lcm.domain.common.tianzhu.manager import TianzhuManager
from paas_lcm.domain.model.action.one_click_scale_out import reset_hosts
from paas_lcm.domain.model.task.progress import TaskGroupProgress
from paas_lcm.domain.model.action.base import FlowAction
from paas_lcm.domain.model.task.task import Task
from paas_lcm.api import utils as api_utils
from paas_lcm.domain.model.host.host import BootstrapHost

LOG: logging.BaseLoggerAdapter = logging.getLogger(__name__)

SCALEIN_STATUS_MAP = {
    'complete': 'init',
    'operating': 'uninstalling',
    'operate-failed': 'uninstall-failed',
}

CALL_COSMOS_INTERVAL = 30000


class OpenPaletteScaleIn(Thread):
    def __init__(self, req, meta):
        super(OpenPaletteScaleIn, self).__init__()
        self.req = req
        self.meta = meta
        self.cluster_id = meta.get('cluster_id')
        self.instance_ids = meta.get('nodes_to_remove', [])
        LOG.info(f"nodes_to_remove: {self.instance_ids}")
        self.type = meta.get('type')
        self.cluster_config = {}
        self.magnum_cluster_id = ''
        # 添加cosmos_style参数，缩容支持'simple'，
        # 改变传给cosmos的参数格式
        self.cosmos_style = meta.get('style', 'default')
        self.status = 'init'
        self.progress = 1
        self.messages = ''
        self.task_id = meta.get('task_id')
        self.ignore_err = True
        self.extra_msg = []
        self.instances = [dict(instance_id=inst_id) for inst_id in
                          self.instance_ids]
        self.magnum_existed = False
        self.use_magnum = False
        self.host_app = hosts.HostsApp(self.req)
        self.clean_up_task_id = self.get_clean_up_task_id()
        self.clean_up_hosts = self.get_clean_up_hosts()
        self.auto_close_task = meta.get('auto_close_task', True)

    def run(self):
        try:
            self.status = 'operating'
            self.messages = 'start to scale in'
            self.update_progress_to_db()
            self._run()
        except Exception as e:
            self.status = 'operate-failed'
            self.messages = 'Openpalette scale in failed'
            LOG.exception("%s: %s", self.messages, e)
            if isinstance(e, DaisyException):
                self.messages += ": %s" % e
            self.update_progress_to_db()
        else:
            if not self.extra_msg:
                self.status = 'complete'
                self.progress = 100
                self.messages = 'Openpalette scale in successfully.'
            else:
                self.status = 'operate-failed'
                self.messages += f", {', '.join(self.extra_msg)}"
            self.update_progress_to_db()
        finally:
            self.add_syslog()
            LOG.info("cluster lock clear")
            paas_cmn.cluster_list_delete(self.cluster_id)
            self.complete_task()

    def complete_task(self):
        if not self.auto_close_task:
            LOG.info('auto_close_task is False, no need to complete task')
            return
        if self.task_id:
            db_api.task_update(self.req.context, self.task_id,
                               {"status": "complete"})

    def recycle_network_with_no_assigned_networks(self):
        try:
            columns = ['id', 'name', 'network_type', 'ip_version']
            filters = {'cluster_id': self.cluster_id,
                       'networks_type': ['PUBLICAPI', 'MANAGEMENT']}
            paas_networks = db_api.column_networks_get(
                self.req.context, columns, filters=filters)
            LOG.info('paas networks: %s' % paas_networks)
            for network in paas_networks:
                assigned_networks = \
                    db_api.get_assigned_networks_by_networks_id([network["id"]])
                if len(assigned_networks) != 0:
                    continue
                filters = {'network_id': network['id']}
                ip_ranges = db_api.ip_range_get_all('used_ips', filters=filters)
                if self._check_network_has_vip(ip_ranges):
                    LOG.info('network %s has vip in used_ips, skip recycle',
                             network['id'])
                    continue

                LOG.info('recycle network, id: %s, name: %s, type: %s, ip_version: %s',
                         network["id"], network["name"], network["network_type"],
                         network["ip_version"])
                db_api.network_destroy(self.req.context, network['id'])
            LOG.info('recycle network finished')
        except Exception as e:
            LOG.exception("recycle network failed, msg: %s" % e)
            for node in self.instances:
                node['is_daisy_deleted_failed'] = True
            self.extra_msg.append("recycle no assigned network failed")
            raise e

    def _check_network_has_vip(self, ip_ranges):
        for ip_range in ip_ranges:
            used_ips = ip_range.get('used_ips', '[]')
            if not used_ips or used_ips == '[]':
                continue
            tmp_used_ips = ast.literal_eval(used_ips)
            if any('vip' in ip_dict.values()
                   for ip_dict in tmp_used_ips):
                return True
        return False

    def set_type(self):
        """
        clean_up hosts info must in clean_up_hosts.
        Set self.type "scale_in" or "clean_up".
        Set to "clean_up" when have a host in clean_up_hosts,
            otherwise "scale_in".
        Returns
        -------

        """
        instance_id_set = set(self.instance_ids)
        clean_up_instance_id_set = {host.get('instance_id') for
                                    host in self.clean_up_hosts}
        if instance_id_set & clean_up_instance_id_set:
            self.type = "clean_up"
        else:
            self.type = "scale_in"

    def _process_instances(self):
        if not self.type:
            LOG.warning(f"operate type: {self.type}")
            self.set_type()
        if self.type == "clean_up":
            self.instances = [node for node in self.clean_up_hosts if
                              node.get('instance_id') in self.instance_ids]
        else:
            host_list = op_cmn.get_host_list_for_scale_in(
                self.req, self.cluster_id)
            self.instances = [node for node in host_list if
                              node.get('instance_id') in self.instance_ids]

    def _run(self) -> None:
        self.cluster_config = db_api.get_cluster_config(
            self.req.context, self.cluster_id)
        global_config = db_api.global_config_get(self.req.context)
        infranw_mode = global_config.get('config_items', {}). \
            get('infranw_mode', '')
        self.magnum_existed = paas_cmn.check_magnum_active(self.req)
        self.use_magnum = (self.magnum_existed and infranw_mode != 'overlay')
        self._process_instances()

        if not self.instances:
            LOG.info('instance %s not existed, no need to '
                     'scale in' % self.instance_ids)
            self.status = 'complete'
            self.progress = 100
            self.messages = 'Openpalette scale in successfully.'
            try:
                self.recycle_network_with_no_assigned_networks()
            except Exception as e:
                LOG.exception("recycle network failed, msg: %s" % e)
                self.status = 'operate-failed'
                self.progress = 0
                self.messages = 'recycle management network failed.'
            self.update_progress_to_db_when_instances_no_exist()
            return

        self.instance_ids = \
            list(map(lambda x: x.get('instance_id'), self.instances))
        self.update_progress_to_db()
        self.add_syslog()
        try:
            if self.type == "clean_up":
                self._clean_up_nodes()
            else:
                self._scale_in_nodes()
        finally:
            self.clean_residual_config()
            if any(node.get('is_success', False) for node in self.instances):
                self.recycle_network_with_no_assigned_networks()

    def _scale_in_nodes(self) -> None:
        self.scale_in_with_cosmos()
        if self._is_need_destroy_os():
            self.destroy_os()
        if self.use_magnum:
            self.scale_in_with_magnum()

    def get_clean_up_task_id(self):
        filters = {
            "type": 'Paas Scale Out',
            "status": "processing",
            "deleted": False
        }
        tasks = db_api.task_get_all(self.req.context, filters=filters)
        if tasks:
            return tasks[0]['id']
        msg = 'no scale out task when clean up nodes, maybe ' \
              'need to clean after paas silence install'
        LOG.info(msg)
        filters = {
            "type": 'Paas Silence Install',
        }
        tasks = db_api.task_get_all(self.req.context, filters=filters)
        if tasks:
            return tasks[0]['id']
        msg = "no scale out task and paas silence install task, skip"
        LOG.warning(msg)
        return None

    def get_clean_up_hosts(self):
        if not self.clean_up_task_id:
            return []
        clean_up_hosts = db_api.get_silence_task_value(
            self.clean_up_task_id, 'clean_up_hosts', [])
        LOG.info(f"need to clean up hosts: {clean_up_hosts}")
        return clean_up_hosts

    def _reset_hosts(self):
        reset_host_action = reset_hosts.ResetHostsAction('reset_hosts', {
            "name": 'reset_hosts',
            "action": {"class_name": 'ResetHostsAction'},
        }, TaskGroupProgress({}), {})
        reset_host_action.reset_action_progress(self.req.context, True)
        reset_host_action.execute(self.req.context)
        return reset_host_action

    def _prepare_task_hosts(self) -> None:
        clean_up_hosts_id = [h.get('host_id') for h in self.instances]
        task = Task(hosts=clean_up_hosts_id, task_id=self.clean_up_task_id)
        self.req.context.task = task

    def parse_action_progress(self, action: FlowAction):
        status = action.progress.status
        return status in [constant.STATUS_COMPLETE, constant.STATUS_OPERATE_FAILED]

    def _is_need_destroy_os(self) -> bool:
        global_config = db_api.global_config_get({})
        tcf_scenario_id = global_config.get('tcf_scenario_id', "")
        if tcf_scenario_id != '3':
            return False

        local_host = HOST_REPO.get_local_host(self.req.context)
        bootstrap_host = BootstrapHost(
            local_host.ip, local_host.user, local_host._root_pwd)
        if not bootstrap_host.is_support_extend_bootstrap():
            return False

        _, cosmos_client = api_utils.prepare_cosmos_client(self.req.context)
        scenario_type = cosmos_client.get_paas_config('scenariotype')
        return scenario_type == 'baremetal'

    def _destroy_os(self) -> reset_hosts.DestroyOsAction:
        destroy_os_action = reset_hosts.DestroyOsAction('reset_hosts', {
            "name": 'reset_hosts',
            "action": {"class_name": 'DestroyOsAction'},
        }, TaskGroupProgress({}), {})
        destroy_os_action.reset_action_progress(self.req.context, True)
        destroy_os_action.execute(self.req.context)
        return destroy_os_action

    def destroy_os(self) -> None:
        if self._is_reset_hosts_executed('destroy_os_executed'):
            LOG.info("destroy os has been executed, skipped")
            return
        self._record_reset_hosts_executed('destroy_os_executed')
        self._prepare_task_hosts()
        action = self._destroy_os()
        wait.poll_immediate_with_timeout_limit(
            10, 60, self.parse_action_progress, action)
        add_info = self.req.context.task.task_info.add_info
        warning_hosts = add_info.get('destroy_os.warning_hosts', [])
        scale_in_add_info = db_api.get_task_info(
            self.req.context, self.task_id).get('add_info', {})
        scale_in_add_info.update({"warning_hosts": warning_hosts})
        db_api.update_task_add_info(self.req.context, self.task_id, scale_in_add_info)
        LOG.info(f"destroy os executed, warning_hosts: {warning_hosts}")

    def _record_reset_hosts_executed(self, step_name_executed: str) -> None:
        value = {step_name_executed: True}
        db_api.update_task_add_info(self.req.context, self.task_id, value)

    def _is_reset_hosts_executed(self, step_name_executed: str) -> bool:
        add_info = db_api.get_task_info(
            self.req.context, self.task_id).get('add_info', {})
        return add_info.get(step_name_executed, False)

    def _is_need_reset_hosts(self):
        add_info = db_api.get_task_info(
            self.req.context, self.task_id).get('add_info', {})
        return add_info.get('need_reset_hosts', False)

    def _clean_up_nodes(self):
        self.scale_in_with_cosmos()
        if self.use_magnum:
            self.scale_in_with_magnum()

        self._delete_failed_hosts_in_discover_host(
            self.clean_up_hosts, 'host_name', 'management_ip')
        hosts_id_list = [host['host_id'] for host in self.instances
                         if host['host_id']]
        if not hosts_id_list:
            step_meta = {'clean_up_hosts': []}
            db_api.update_silence_task(self.req.context, self.clean_up_task_id,
                                       step_meta)
            LOG.info("no need to delete host")
            return
        self.clear_overlay2_networks(hosts_id_list)
        delete_failed_hosts = self.host_app.delete_paas_cluster_hosts(
            hosts_id_list)
        if delete_failed_hosts:
            msg = 'delete host error: %s' % delete_failed_hosts
            LOG.error(msg)
            self.extra_msg.append(msg)
        step_meta = {'clean_up_hosts': []}
        db_api.update_silence_task(self.req.context, self.clean_up_task_id,
                                   step_meta)
        LOG.info("clean up hosts success")

    def clear_overlay2_networks(self, host_id_list):
        global_config = db_api.global_config_get({})
        tcf_scenario_id = global_config.get('tcf_scenario_id', "")
        infranw_mode = global_config.get('config_items', {}).get(
            'infranw_mode', '')
        LOG.info("tcf_scenario_id:%s, infranw_mode:%s" % (tcf_scenario_id,
                                                          infranw_mode))
        if tcf_scenario_id == '2' and infranw_mode == 'overlay':
            columns = 'id,name,interfaces'
            hosts_meta = db_api.column_hosts_get(self.req.context,
                                                 columns,
                                                 hosts_id=host_id_list)
            hosts_info = []
            for host_meta in hosts_meta:
                host_info = {'node_name': host_meta['name']}
                for interface in host_meta.get('interfaces', []):
                    for network in interface.get('assigned_networks', []):
                        ip = network['ip']
                        ip_version = utils.get_ip_version(ip)
                        ip_type = network['network_type']
                        ip_key = self.get_ip_key(ip_version, ip_type)
                        if ip_key:
                            host_info[ip_key] = ip
                if len(host_info) > 1:
                    hosts_info.append(host_info)
            LOG.info("hosts_info:%s" % hosts_info)
            if hosts_info:
                OverlayNetworkDeal().clean_scale_out_network(hosts_info)

    def get_ip_key(self, ip_version, ip_type):
        key = ''
        if ip_type == 'MANAGEMENT':
            if ip_version == 'IPv6':
                key = 'net_api_ipv6'
            if ip_version == 'IPv4':
                key = 'net_api_ipv4'
        if ip_type == 'PUBLICAPI':
            if ip_version == 'IPv6':
                key = 'net_iapi_ipv6'
            if ip_version == 'IPv4':
                key = 'net_iapi_ipv4'
        return key

    def _delete_failed_hosts_in_discover_host(self, hosts_list,
                                              name_key, ip_key):
        for host in hosts_list:
            host_ip = host.get(ip_key)
            if not host_ip:
                continue
            discover_host = db_api.get_discover_hosts_by_ip(
                self.req.context, host_ip)
            if discover_host and discover_host.get('status') == \
                    'DISCOVERY_FAILED':
                db_api.discover_host_destroy(
                    self.req.context, discover_host.get("id"))
                LOG.info(f"delete {host.get(name_key)}:{host_ip} in "
                         f"discover host table successfully")

    def scale_in_with_cosmos(self) -> None:
        cosmos_host = op_cmn.get_cosmos_host(self.req)
        self.cosmos_client = cosmosclient.CosmosClient(cosmos_host['ip'])
        self.messages = 'openpalette scaling in with cosmos'
        LOG.info(self.messages)
        paas_uuid = self.cluster_config.get('paas_cluster', {}).get('id')
        if not paas_uuid:
            raise DaisyException('no paas uuid found in daisy, '
                                 'please complete paas deployment first')

        scale_in_params = self.generate_cosmos_params()
        try:
            LOG.info('start to scale in by cosmos, params: %s' %
                     scale_in_params)
            if self.type == "clean_up":
                LOG.info(f"clean up params: {scale_in_params}")
                ret = self.cosmos_client.clean_up_openpalette(
                    paas_uuid, scale_in_params)
            else:
                ret = self.cosmos_client.scale_in_openpalette(
                    paas_uuid, scale_in_params)
            time.sleep(30)
            LOG.info('cosmos scale in response: %s' % ret)
            paas_time_out = int(ret.get('timeout', 5400) * 1000)
            retry_meta = dict(retry_on_result=op_cmn._retry_on_false,
                              wait_fixed=CALL_COSMOS_INTERVAL,
                              stop_max_delay=paas_time_out)
            res = Retrying(**retry_meta).call(
                self._check_scale_in_result, paas_uuid)
            if res != 'success':
                raise DaisyException(self.messages)
            LOG.info('cosmos scaled in successfully')
        except RetryError as e:
            LOG.exception(e)
            raise DaisyException('cosmos operate timeout')
        except Exception as e:
            LOG.exception(e)
            raise

    def generate_cosmos_params(self):
        if self.cosmos_style == 'simple':
            return {'nodes': self.instance_ids} if self.type == "clean_up" \
                else {'style': self.cosmos_style, 'nodes': self.instance_ids}
        return {'nodes': self.instance_ids} if self.type == "clean_up" \
            else self.instance_ids

    def _get_cosmos_scale_in_state(self, paas_uuid):
        if self.type == "clean_up":
            return self.cosmos_client.clean_up_progress(paas_uuid)
        else:
            return self.cosmos_client.scale_in_progress(paas_uuid)

    def _check_scale_in_result(self, paas_uuid):
        try:
            scale_in_result = self._get_cosmos_scale_in_state(paas_uuid)
            LOG.info('cosmos scale in result: %s' % scale_in_result)
            scale_in_progress = scale_in_result.get('progress')
            if scale_in_progress:
                self.progress = int(int(scale_in_progress.strip('%')) * 0.9) or 1
            self.messages = 'PaaS resource: ' + (
                scale_in_result.get('message') or 'scaling')
            self.handle_instance_state(scale_in_result)
            if self._is_need_tianzhu_scale_in(scale_in_result):
                scale_in_result = self.deal_tianzhu_scale_in(scale_in_result)
            self.update_openpalette_progress(scale_in_result)
            if self.use_magnum:
                self._deal_use_magnum_progress()
            self.update_progress_to_db()
            if scale_in_result.get('status') in ('success', 'failed'):
                return scale_in_result.get('status')
        except Exception as e:
            LOG.exception(e)
            raise

    def _is_need_tianzhu_scale_in(self, scale_in_result):
        global_config = db_api.global_config_get({})
        tcf_scenario_id = global_config.get('tcf_scenario_id', "")
        if tcf_scenario_id == '2' and self.type != "clean_up" and \
                scale_in_result.get('status') in ('success', 'failed'):
            return True
        return False

    def _deal_use_magnum_progress(self):
        self.progress = int(self.progress * 0.5) or 1
        for node in self.instances:
            if node.get('is_success'):
                node['is_success'] = False

    def fail_instances_status(self):
        for node in self.instances:
            node.pop('is_success', None)
            node['is_failed'] = True

    def deal_tianzhu_scale_in(self, scale_in_result: dict) -> dict:
        result = copy.deepcopy(scale_in_result)
        try:
            scale_in_hosts_ids = [
                node.get('host_id', '') for node in self.instances
                if node.get('host_id')
            ]
            if not scale_in_hosts_ids:
                LOG.info("no hosts to remove from tianzhu data")
                return result

            scale_in_hosts = HOST_REPO.get_hosts_by_id(
                self.req.context, scale_in_hosts_ids)
            LOG.info(f"removing {len(scale_in_hosts)} hosts from tianzhu data")

            manager = TianzhuManager(self.req.context)
            manager.remove_hosts_from_agents(scale_in_hosts)
            LOG.info("hosts removed from agents successfully")

            controller_hosts = manager.query_servers_hosts()
            LOG.info("refresh all controllers agents.yml")
            success_ids, failed_ids = manager.refresh_all_controllers_agents_yaml(
                controller_hosts)

            LOG.info(
                f"refresh agents.yml result: success={len(success_ids)}, "
                f"failed={len(failed_ids)}, failed_ids={failed_ids}")

            LOG.info("tianzhu data update completed after scale in")
            return result
        except Exception as e:
            msg = 'failed to delete ips from agents yaml'
            LOG.exception(e)
            self.fail_instances_status()
            self.messages = msg
            self.progress = 99
            result['message'] = msg
            result['progress'] = "99"
            result['status'] = 'failed'
            return result

    def update_openpalette_progress(self, scale_in_state):
        update_progress_value = []
        node_progress = int(scale_in_state.get('progress', '0').strip('%'))
        is_node_ignore_failed = self.is_node_ignore_failed(scale_in_state)
        for node in self.instances:
            if not node.get('host_id'):
                continue
            status_meta = {'host': node['host_id'], 'target': 'openpalette',
                           'type': 'life_cycle', 'progress': node_progress,
                           'messages': scale_in_state.get('message', '')}
            if node.get('is_success'):
                status_meta['status'] = 'init'
            elif node.get('is_failed'):
                status_meta['status'] = 'uninstall-failed'
                if is_node_ignore_failed:
                    status_meta['status'] = 'active'
            else:
                status_meta['status'] = 'uninstalling'
            update_progress_value.append(status_meta)
        if update_progress_value:
            LOG.info('update_progress_value: %s' % update_progress_value)
            api_cmn.set_host_target_status(update_progress_value)

    def is_node_ignore_failed(self, scale_in_state):
        if 'additional_err_code' in scale_in_state:
            err_code = scale_in_state.get('additional_err_code', 0)
            if isinstance(err_code, int) and 1 <= err_code <= 100:
                return True
        return False

    def handle_instance_state(self, scale_in_state):
        failed_hosts = scale_in_state.get('failed_hosts', [])
        success_hosts = (scale_in_state.get('success_hosts', [])
                         + scale_in_state.get('unmanaged_hosts', []))

        self.ignore_err = self.check_additional_err_code(scale_in_state)
        for node in self.instances:
            if node['instance_id'] in failed_hosts:
                node['is_failed'] = True
            if node['instance_id'] in success_hosts:
                node['is_success'] = True

    def check_additional_err_code(self, scale_in_state):
        """when false, the failed node is automatically
           selected and cannot be modified"""
        if 'additional_err_code' in scale_in_state:
            err_code = scale_in_state.get('additional_err_code', 0)
            can_ignore_min_err_code = 1
            can_ignore_max_err_code = 100
            if not isinstance(err_code, int) or \
                    err_code < can_ignore_min_err_code or \
                    err_code > can_ignore_max_err_code:
                return False
        return True

    def scale_in_with_magnum(self):
        self.magnum_cluster_id = self.cluster_config.get(
            'magnum_cluster', {}).get('id')
        if not self.magnum_cluster_id:
            raise DaisyException('no magnum cluster, can not scale in')

        paas_account = self.cluster_config.get('paas_account', {})
        paas_project = paas_account.get(
            'project_name') or op_cmn.DEFAULT_PROJ_NAME
        self.magnum_client = tecsclient.MagnumClient(paas_project)
        magnum_params = self.generate_magnum_params()
        LOG.info('start to scale in by magnum, params: %s' % magnum_params)
        nodes_to_remove = magnum_params.get('nodes_to_remove', [])
        if nodes_to_remove:
            self.magnum_client.resize_cluster(
                self.magnum_cluster_id, magnum_params)
            self.wait_magnum_resize_completed()
        for node in self.instances:
            if node.get('instance_id') not in nodes_to_remove:
                LOG.info('node %s not in magnum, set success' %
                         node.get('instance_id'))
                node['is_success'] = True
        self.update_progress_to_db()

    def generate_magnum_params(self):
        cluster_info = self.magnum_client.get_cluster_info(
            self.magnum_cluster_id) or {}
        node_infos = cluster_info.get('node_infos') or []
        nodes_to_remove = [node.get('instance_id') for node in node_infos
                           if node.get('instance_id') in self.instance_ids]
        return {'nodes_to_remove': nodes_to_remove,
                'labels': {'call_P-Init': False}}

    @utils.loop_wait_decorator(15, op_cmn.SCALE_IN_TIME)
    def wait_magnum_resize_completed(self):
        scale_in_progress = self.get_magnum_progress()
        self.progress = 50 + int(scale_in_progress['progress'] * 0.5)
        self.messages = scale_in_progress['messages']
        self.handle_instance_state(scale_in_progress)
        self.update_progress_to_db()
        if scale_in_progress['status'] == 'complete':
            LOG.info('magnum scale in completed')
            for node in self.instances:
                node['is_success'] = True
            self.update_progress_to_db()
            return True
        elif scale_in_progress['status'] == 'operate-failed':
            raise DaisyException(self.messages)

    def get_magnum_progress(self):
        cluster_info = self.magnum_client.get_cluster_info(
            self.magnum_cluster_id) or {}
        cluster_status = cluster_info.get('status')
        status_detail = cluster_info.get('status_reason') or ''
        health_detail = cluster_info.get('health_status_reason') or {}
        LOG.info('magnum cluster status: %s, status_reason: %s, '
                 'health_status_reason: %s' % (
                     cluster_status, status_detail, health_detail))
        cluster_scalein_state = health_detail.get('cluster_scalein_state', {})
        LOG.info('magnum cluster scalein state: %s' % cluster_scalein_state)
        scale_in_progress = dict()
        status = cluster_scalein_state.get('status')
        if op_cmn.MAGNUM_STATUS.get(status):
            scale_in_progress['status'] = op_cmn.MAGNUM_STATUS[status]
            scale_in_progress['progress'] = \
                cluster_scalein_state.get('progress', 0)
            scale_in_progress['messages'] = 'IaaS resource: ' + \
                                            (cluster_scalein_state.
                                             get('description', '')
                                             or 'doing')
            scale_in_progress['success_hosts'] = \
                cluster_scalein_state.get('success_hosts', [])
            scale_in_progress['failed_hosts'] = \
                cluster_scalein_state.get('failed_hosts', [])
        else:
            msg = 'unknown magnum cluster status: %s' % cluster_scalein_state
            LOG.error(msg)
            scale_in_progress['status'] = 'operate-failed'
            scale_in_progress['progress'] = 1
            scale_in_progress['messages'] = msg

        LOG.info('magnum scale in progress: %s' % scale_in_progress)
        return scale_in_progress

    def update_progress_to_db(self):
        for node in self.instances:
            node['status'] = self.status
            node['progress'] = self.progress
            node['messages'] = self.messages
            if node.get('is_failed'):
                node['status'] = 'operate-failed'
            if node.get('is_daisy_deleted_failed'):
                node['status'] = 'operate-failed'
                node['messages'] = ', '.join(self.extra_msg)
        cluster_config = {
            'scale_in_progress': {'status': self.status,
                                  'progress': self.progress,
                                  'messages': self.messages,
                                  'instances': self.instances,
                                  'ignore_err': self.ignore_err}}
        LOG.info('update scale in progress: %s' % cluster_config)
        db_api.update_cluster_config(
            self.req.context, self.cluster_id, cluster_config)
        add_info = db_api.get_task_info(
            self.req.context, self.task_id).get('add_info', {})
        add_info['status'] = self.status
        if self.task_id:
            db_api.update_task_info(
                self.req, self.task_id,
                {'progress': cluster_config['scale_in_progress'],
                 'add_info': add_info,
                 'messages': self.messages})

    def update_progress_to_db_when_instances_no_exist(self):
        cluster_config = {
            'scale_in_progress': {'status': self.status,
                                  'progress': self.progress,
                                  'messages': self.messages,
                                  'instances': self.instances,
                                  'ignore_err': self.ignore_err}}
        LOG.info('update scale in progress: %s' % cluster_config)
        db_api.update_cluster_config(
            self.req.context, self.cluster_id, cluster_config)
        add_info = db_api.get_task_info(
            self.req.context, self.task_id).get('add_info', {})
        add_info['status'] = self.status
        if self.task_id:
            db_api.update_task_info(
                self.req, self.task_id,
                {'progress': self.cluster_config['scale_in_progress'],
                 'add_info': add_info,
                 'messages': self.messages})

    def _recycle_unused_ips(self, used_ips):
        try:
            LOG.info('recycle scale-in instance ips: %s' % used_ips)
            networks.Controller().recycle_not_used_ips_for_paas(
                self.req, self.cluster_id, ips_list=used_ips,
                including_assigned_networks=False)
        except Exception as e:
            msg = 'recycle instance ips failed, please recycle manually.'
            LOG.error("%s: %s", msg, utils.exception_to_str(e))
            for node in self.instances:
                node['is_daisy_deleted_failed'] = True
            self.extra_msg.append(msg)
            raise e

    def _delete_ironic_paas_nodes(self, bm_instances):
        ironic_hosts_id = list(map(lambda x: x['host_id'], bm_instances))
        ironic_hosts_name = \
            list(map(lambda x: x['host_name'], bm_instances))
        try:
            LOG.info('unregister ironic host: %s' % ironic_hosts_name)
            meta = {'hosts_id': ironic_hosts_id}
            ironic_api.Controller().ironic_delete_paas_nodes(self.req, meta)
            LOG.info('unregister ironic host successfully')
        except Exception as e:
            msg = ('unregister ironic host failed, please unregister '
                   'and delete host manually on daisy.')
            LOG.error(f"unregister ironic host failed: {e}")
            for node in self.instances:
                node['is_daisy_deleted_failed'] = True
            self.extra_msg.append(msg)
            raise e

    def _delete_nodes_in_daisy_db(self):
        try:
            hosts_id_list = self.get_hosts_list()
            LOG.info('delete hosts in daisy db: %s' % hosts_id_list)
            if not hosts_id_list:
                return
            delete_failed_hosts = \
                self.host_app.delete_paas_cluster_hosts(hosts_id_list)
            if delete_failed_hosts:
                msg = 'delete host error in daisy db: %s' % delete_failed_hosts
                LOG.error(msg)
                self.extra_msg.append(msg)
                for node in self.instances:
                    if node.get('host_name', '') in delete_failed_hosts:
                        node['is_daisy_deleted_failed'] = True
        except Exception as e:
            msg = 'delete host failed, please delete manually on daisy.'
            LOG.error(msg)
            LOG.exception(utils.exception_to_str(e))
            for node in self.instances:
                node['is_daisy_deleted_failed'] = True
            self.extra_msg.append(msg)
            raise e

    def clean_residual_config(self):
        LOG.info('start to clean residual config for hosts: %s'
                 % self.instances)
        used_ips = self.get_used_ips()
        if used_ips:
            self._recycle_unused_ips(used_ips)
        bm_instances = filter(
            lambda x: x.get('type') == 'BM' and x.get('host_id') and x.get(
                'status') == 'complete', self.instances)
        if bm_instances and self.use_magnum:
            self._delete_ironic_paas_nodes(bm_instances)
        self._delete_nodes_in_daisy_db()
        LOG.info('clean residual config end')

    def get_used_ips(self):
        used_ips = []
        for instance in self.instances:
            if not instance.get('is_success'):
                continue
            node_nets = instance.get('node_nets', {})
            for item in node_nets.values():
                if isinstance(item, six.string_types):
                    used_ips.append(item)
                elif isinstance(item, list):
                    used_ips.extend(item)
        used_ips = list(set(filter(None, used_ips)))
        LOG.info('instance %s used ip list: %s', instance.get('host_name'), used_ips)
        return used_ips

    def add_syslog(self):
        hosts_name = [inst['host_name'] for inst in self.instances
                      if inst.get('host_name')]
        params_detail = {'targets': 'openpalette', 'hosts': hosts_name}
        status_map = {
            'init': 'processing',
            'operating': 'processing',
            'operate-failed': 'failed',
            'complete': 'success'
        }
        meta = {
            'name': 'Paas Scale In',
            'name_i18n': 'Paas Scale In',
            'params': params_detail,
            'params_i18n': params_detail,
            'status': status_map[self.status]
        }
        api_cmn.add_syslog_by_calla(self.req, meta)

    def get_hosts_list(self):
        hosts_id = []
        for node in self.instances:
            if (not node.get('host_id') or not node.get('is_success')):
                continue
            hosts_id.append(node['host_id'])
        if not hosts_id:
            return
        return hosts_id
