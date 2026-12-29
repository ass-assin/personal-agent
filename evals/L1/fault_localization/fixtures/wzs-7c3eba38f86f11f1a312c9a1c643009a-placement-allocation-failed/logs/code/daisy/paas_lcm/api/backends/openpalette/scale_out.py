import time
import copy
from threading import Thread
from paas_lcm.common import utils
from oslo_log import log as logging
from retrying import RetryError, Retrying
import daisy.db.sqlalchemy.api as db_api
from paas_lcm.domain.common.tianzhu.manager import TianzhuManager
from paas_lcm.infra.repo.host_repo import HOST_REPO
from paas_lcm.api import common as api_cmn
from paas_lcm.infra.client import tecsclient
from paas_lcm.common import common as paas_cmn
from paas_lcm.api.backends.openpalette import common as op_cmn
from paas_lcm.infra.client import cosmosclient
from paas_lcm.api.backends.caisson import caissonclient
from paas_lcm.api.backends.openpalette import silence_task_common as silence_cmn
from paas_lcm.common import aes
from paas_lcm.common import constant

LOG = logging.getLogger(__name__)


class OpenPaletteScaleOut(Thread):
    def __init__(self, req, meta, task_id=None):
        super(OpenPaletteScaleOut, self).__init__()
        self.req = req
        self.meta = meta
        self.cluster_id = meta.get('cluster_id')
        self.excel_data = meta.get('excel_data')
        self.invoker = meta.get('invoker')
        self.deploy_mode = {}
        self.cluster_config = {}
        self.magnum_cluster_id = ''
        self.created_flavor = []
        self.magnum_client = None
        self.cosmos_client = None
        self.paas_project = ''
        self.paas_uuid = ''
        self.tcf_scenario_id = ''
        self.status = 'init'
        self.progress = 0
        self.messages = ''
        self.invoke_func = {
            'magnum': self.scale_out_with_magnum,
            'cosmos': self.scale_out_with_cosmos
        }
        self.node_host_map = {}
        self.host_status_meta = {}
        self.task_id = task_id

    def run(self):
        try:
            self.status = 'operating'
            self.messages = 'scale out is doing'
            self.update_progress_to_db()
            self._run()
        except Exception as e:
            self.status = 'operate-failed'
            self.messages = \
                'paas scale out failed: %s' % utils.exception_to_str(e)
            LOG.exception(self.messages)
            self.update_progress_to_db()
        else:
            self.status = 'complete'
            self.progress = 100
            self.messages = 'openpalette scale out successfully'
            self.update_progress_to_db()

    def _run(self):
        self.node_host_map = self.get_node_host_map()
        self.cluster_config = db_api.get_cluster_config(
            self.req.context, self.cluster_id)
        self.deploy_mode = api_cmn.get_deploy_mode(self.req.context)
        self.tcf_scenario_id = self.deploy_mode.get('tcf_scenario_id')
        if self.invoker not in ('cosmos', 'magnum'):
            raise Exception('no valid invoker, such as cosmos/magnum')
        self.invoke_func[self.invoker]()

    def get_node_host_map(self):
        node_host_map = {}
        for node in self.excel_data['nodes']:
            if not node.get('host_id') or not node.get('uuid'):
                LOG.warning('no host_id or uuid in node, %s' % node)
                continue
            target_status = db_api.get_hosts_status_by_targetname(
                self.req.context, 'openpalette', [node['host_id']])
            status = target_status.get(node['host_id'], {}).get('status')
            if status and status in ('active'):
                LOG.info('host %s openpalette state is existed, skip' %
                         node['host_id'])
                continue
            node_host_map[node['uuid']] = node['host_id']
        LOG.info('scale out node_host_map: %s' % node_host_map)
        return node_host_map

    def scale_out_with_magnum(self):
        self.magnum_cluster_id = self.cluster_config.get(
            'magnum_cluster', {}).get('id')
        if not self.magnum_cluster_id:
            raise Exception('no magnum cluster, can not scale out')
        paas_account = self.cluster_config.get('paas_account', {})
        self.paas_project = paas_account.get(
            'project_name') or op_cmn.DEFAULT_PROJ_NAME

        if self.tcf_scenario_id not in ('5', '6', '3'):
            excel_nodes = self.excel_data.get('nodes')
            excel_server_group = self.excel_data.get('server_group')
            flavor_list = op_cmn.generate_flavor_info(excel_nodes)
            self.created_flavor = op_cmn.create_paas_flavor(
                self.req, flavor_list)
            op_cmn.update_flavor_to_db(self.req, self.cluster_id,
                                       self.created_flavor)
            op_cmn.create_server_group_and_update_excel(
                excel_nodes, excel_server_group, self.paas_project)

        try:
            self.magnum_client = tecsclient.MagnumClient(self.paas_project)
            magnum_params = self.generate_magnum_params()
            LOG.info('start to scale out by magnum')
            self.magnum_client.resize_cluster(
                self.magnum_cluster_id, magnum_params)
            LOG.info('magnum scale out completely')
            self.wait_magnum_resize_completed()
            scale_out_nodes = magnum_params['labels']['OpenPalette_template'].\
                get('nodes', [])
            clean_up_hosts = db_api.get_silence_task_value(
                self.task_id, "clean_up_hosts", []
            )
            if not clean_up_hosts:
                clean_up_hosts = silence_cmn.build_silence_task_meta(
                    scale_out_nodes)
            silence_cmn.update_step_status_2_silence_task(
                self.req, self.task_id, clean_up_hosts,
                silence_cmn.SCALE_OUT_WITH_MAGNUM_STEP, 'complete')
        except Exception:
            LOG.exception('magnum scaled out failed, start to clean resource')
            self.clean_residual_config()
            raise

    def scale_out_with_cosmos(self):
        try:
            caissonclient.turn_off_shield_switch()
            self.messages = 'openpalette scaling out with cosmos'
            LOG.info(self.messages)
            self.paas_uuid = self.cluster_config.get(
                'paas_cluster', {}).get('id')
            if not self.paas_uuid:
                raise Exception('no paas uuid found in daisy, please complete '
                                'paas deployment first')
            cosmos_host = op_cmn.get_cosmos_host(self.req)
            self.cosmos_client = cosmosclient.CosmosClient(
                cosmos_host['ip'], paas_uuid=self.paas_uuid)
            params = self._get_scale_out_params()
            management_vip = paas_cmn.get_daisy_management_vip()
            cosmos_query_param = None
            if hasattr(self, 'one_touch_expansion_task_id'):
                cosmos_query_param = {
                    'log_server': utils.join_ip_port(management_vip, constant.LOG_SERVER_PORT),  # noqa
                    'transaction_id': self.one_touch_expansion_task_id
                }
            ret = self.cosmos_client.scale_out_openpalette(
                params, cosmos_query_param)
            LOG.info('cosmos scale out response: %s' % ret)

            self.host_status_meta = {host_id: 'installing' for host_id
                                     in self.node_host_map.values()}
            time.sleep(60)
            timeout = int(ret.get('timeout', 5400) * 1000)
            retry_meta = dict(retry_on_result=op_cmn._retry_on_false,
                              wait_fixed=60000,
                              stop_max_delay=timeout)
            res = Retrying(**retry_meta).call(self._check_scale_out_result)

            if res != 'success':
                raise Exception(self.messages)
            else:
                LOG.info('cosmos scaled out successfully')
        except RetryError as e:
            self.host_status_meta = {host_id: 'install-failed' for host_id
                                     in self.node_host_map.values()}
            LOG.error(e)
            clean_up_hosts = db_api.get_silence_task_value(
                self.task_id, 'clean_up_hosts', [])
            silence_cmn.update_step_status_2_silence_task(
                self.req, self.task_id, clean_up_hosts,
                silence_cmn.SCALE_OUT_WITH_COSMOS_STEP, 'failed')
            raise Exception('cosmos scaled out timeout')
        except Exception as e:
            LOG.exception(e)
            clean_up_hosts = db_api.get_silence_task_value(
                self.task_id, 'clean_up_hosts', [])
            silence_cmn.update_step_status_2_silence_task(
                self.req, self.task_id, clean_up_hosts,
                silence_cmn.SCALE_OUT_WITH_COSMOS_STEP, 'failed')
            raise Exception('cosmos scale out failed: %s' % e)
        else:
            clean_up_hosts = db_api.get_silence_task_value(
                self.task_id, 'clean_up_hosts', [])
            silence_cmn.update_step_status_2_silence_task(
                self.req, self.task_id, clean_up_hosts,
                silence_cmn.SCALE_OUT_WITH_COSMOS_STEP, 'complete')
            self.update_config_after_scale_out()
        finally:
            caissonclient.turn_on_shield_switch()

    def _get_net_api_info(self):
        net_api_info = {'name': 'net_api', 'type': 'net_api'}
        columns = ['ip_ranges', 'id', 'name']
        filters = {'cluster_id': self.cluster_id, 'network_type': 'MANAGEMENT'}
        paas_manage_networks = db_api.column_networks_get(
            self.req.context, columns, filters=filters)
        net_api_info['cidrs'] = {ip_range['cidr']
                                 for network in paas_manage_networks
                                 for ip_range in network.get('ip_ranges', [])
                                 if ip_range.get('cidr')}
        net_api_info['cidrs'] = list(net_api_info['cidrs'])
        return net_api_info

    def _get_scale_out_params(self) -> dict:
        excel_data = copy.deepcopy(self.excel_data)

        excel_nodes = excel_data.get('nodes', [])

        if self.tcf_scenario_id == '2':
            host_id_to_discover = op_cmn.build_host_id_to_discover_host_map(
                self.req.context, excel_nodes)
            host_id_to_host = op_cmn.build_host_id_to_host_map(
                self.req.context, excel_nodes)
            for node in excel_nodes:
                op_cmn.enrich_node_with_ipmi_info(node, host_id_to_discover)
                op_cmn.enrich_node_with_os_installer(node, host_id_to_host)

        for node in excel_nodes:
            op_cmn.sanitize_node_config(node)

        if not excel_data.get('networks', []):
            net_api_info = self._get_net_api_info()
            excel_data['networks'] = [net_api_info]

        return excel_data

    def _check_scale_out_result(self):
        try:
            scale_out_state = self.cosmos_client.scale_out_progress()
            LOG.info('cosmos scale out state: %s' % scale_out_state)
            db_api.update_silence_task(self.req.context, self.task_id,
                                       {'Scale Out Cluster': scale_out_state})

            self.handle_instance_state(scale_out_state)
            status = scale_out_state.get('status')
            if status in ('success', 'failed'):
                global_config = db_api.global_config_get(self.req.context)
                tcf_scenario_id = global_config.get('tcf_scenario_id')
                if tcf_scenario_id in ["2"]:
                    self._install_tianzhu_on_active_hosts()
            self.update_progress_to_db()
            if status in ('success', 'failed'):
                host_status = {host_status for host_status
                               in self.host_status_meta.values()}
                if 'install-failed' in host_status:
                    return 'failed'
                return status
        except Exception as e:
            LOG.exception(e)

    def _install_tianzhu_on_active_hosts(self):
        target_hosts_ids = [host_id for host_id, status in
                            self.host_status_meta.items() if status == 'active']
        if not target_hosts_ids:
            LOG.info('no active hosts to install tianzhu')
            return

        target_hosts = HOST_REPO.get_hosts_by_id(
            self.req.context, target_hosts_ids)
        finish_hosts_ids = TianzhuManager(self.req.context).install_on_minion(
            target_hosts)

        failed_ids = self._mark_failed_hosts(target_hosts_ids, finish_hosts_ids)
        self._handle_tianzhu_update(target_hosts, finish_hosts_ids, failed_ids)

    def _handle_tianzhu_update(self, target_hosts, finish_hosts_ids, failed_ids):
        if finish_hosts_ids:
            success_hosts = [host for host in target_hosts
                             if host.id in finish_hosts_ids]
            self._update_tianzhu_data(success_hosts, finish_hosts_ids, failed_ids)

        if failed_ids:
            self.messages = "exists hosts install tianzhu failed"

    def _mark_failed_hosts(self, target_hosts_ids, finish_hosts_ids):
        failed_ids = []
        for host_id in target_hosts_ids:
            if host_id not in finish_hosts_ids:
                self.host_status_meta[host_id] = 'install-failed'
                failed_ids.append(host_id)
        return failed_ids

    def _update_tianzhu_data(self, success_hosts, finish_hosts_ids, failed_ids):
        try:
            LOG.info("update tianzhu data after tianzhu installation")

            LOG.info(f"adding {len(success_hosts)} minions to agents")
            manager = TianzhuManager(self.req.context)
            manager.add_hosts_to_agents(success_hosts)
            LOG.info("agents data update completed")

            LOG.info("refreshing all controllers agents.yml")
            controller_hosts = manager.query_servers_hosts()
            success_ids, failed_ids = manager.refresh_all_controllers_agents_yaml(
                controller_hosts)

            LOG.info(
                f"refresh agents.yml result: success={len(success_ids)}, "
                f"failed={len(failed_ids)}, failed_ids={failed_ids}")

            return True
        except Exception as e:
            LOG.exception(f"failed to update tianzhu data: {e}")
            for host_id in finish_hosts_ids:
                self.host_status_meta[host_id] = 'install-failed'
                failed_ids.append(host_id)
            self.messages = "exists hosts install tianzhu failed"
            return False

    def handle_instance_state(self, scale_out_state):
        scale_out_status = scale_out_state.get('status')
        scale_out_progress = scale_out_state.get('progress')
        if scale_out_progress:
            self.progress = int(scale_out_progress.strip('%'))
        self.messages = scale_out_state.get('message', '')

        if scale_out_status == 'success':
            if 'success_hosts' in scale_out_state:
                # Partially successful; partially failed
                self.set_hosts_status_by_success_hosts(
                    scale_out_state['success_hosts'])
            else:
                self.host_status_meta = {host_id: 'active' for host_id
                                         in self.node_host_map.values()}
            related_hosts = scale_out_state.get('related_hosts', [])
            db_api.update_cluster_config(
                self.req.context, self.cluster_id,
                {'related_hosts_for_secure': related_hosts})
        elif scale_out_status == 'failed':
            if 'success_hosts' in scale_out_state:
                self.set_hosts_status_by_success_hosts(
                    scale_out_state['success_hosts'])
            else:
                self.host_status_meta = {host_id: 'install-failed' for host_id
                                         in self.node_host_map.values()}

    def set_hosts_status_by_success_hosts(self, success_hosts):
        for node_uuid, host_id in self.node_host_map.items():
            if node_uuid in success_hosts:
                self.host_status_meta[host_id] = 'active'
            else:
                self.host_status_meta[host_id] = 'install-failed'

    def _get_new_nodes_for_magnum(self, excel_nodes):
        new_excel_nodes = []
        cur_hosts_id = [node['host_id'] for node in excel_nodes
                        if node.get('host_id')]
        if cur_hosts_id:
            target_status = db_api.get_hosts_status_by_targetname(
                self.req.context, 'openpalette', cur_hosts_id)
            for node in excel_nodes:
                if not node.get('host_id'):
                    new_excel_nodes.append(node)
                    continue
                status = target_status.get(node['host_id'], {}).get('status')
                if status and status != 'install-failed':
                    LOG.info('host %s openpalette state is existed, skip' %
                             node['host_id'])
                    continue
                new_excel_nodes.append(node)
        else:
            new_excel_nodes = excel_nodes
        if not new_excel_nodes:
            msg = 'no new minion node in excel'
            LOG.error(msg)
            raise Exception(msg)
        return new_excel_nodes

    def generate_magnum_params(self):
        if not self.excel_data:
            raise Exception('no excel_data')

        excel_nodes = self.excel_data.get('nodes', [])
        new_excel_nodes = self._get_new_nodes_for_magnum(excel_nodes)
        self.excel_data['nodes'] = new_excel_nodes
        for infra_info in self.excel_data.get("infrastructure_info", []):
            if infra_info["config_item"] == "Auth-Key":
                infra_info["config_value"] = aes.aes_decrypt(
                    infra_info["config_value"])
                break
        nodes_extra_info = op_cmn.generate_nodes_extra_info(
            self.req, self.cluster_id, self.excel_data)
        op_cmn.update_excel_node_config(self.excel_data, nodes_extra_info)

        labels = {'OpenPalette_template': self.excel_data,
                  'call_P-Init': False}
        if op_cmn.check_if_need_image(new_excel_nodes):
            labels['glance_image_id'] = self.get_used_image_id()

        params = {'labels': labels}
        LOG.info(utils.desensitization_for_dict_string(
            'cluster params: %s' % params))
        return params

    @utils.loop_wait_decorator(15, op_cmn.SCALE_OUT_TIME)
    def wait_magnum_resize_completed(self):
        scale_out_progress = self.get_magnum_progress()
        self.progress = scale_out_progress['progress']
        self.messages = scale_out_progress['messages']
        self.update_progress_to_db()
        if scale_out_progress['status'] == 'complete':
            LOG.info('magnum scale out completed')
            return True
        elif scale_out_progress['status'] == 'operate-failed':
            raise Exception(self.messages)

    def get_magnum_progress(self):
        cluster_info = self.magnum_client.get_cluster_info(
            self.magnum_cluster_id) or {}
        cluster_status = cluster_info.get('status')
        status_detail = cluster_info.get('status_reason') or ''
        health_detail = cluster_info.get('health_status_reason') or {}
        LOG.info('cluster status: %s, status_reason: %s, '
                 'health_status_reason: %s' % (
                     cluster_status, status_detail, health_detail))
        cluster_scaleout_state = \
            health_detail.get('cluster_scaleout_state', {})
        LOG.info('magnum cluster scaleout state: %s' % cluster_scaleout_state)
        scale_out_progress = dict()
        status = cluster_scaleout_state.get('status')
        if op_cmn.MAGNUM_STATUS.get(status):
            scale_out_progress['status'] = op_cmn.MAGNUM_STATUS[status]
            scale_out_progress['progress'] = \
                5 + int(cluster_scaleout_state.get('progress', 0) * 0.95)
            scale_out_progress['messages'] = \
                cluster_scaleout_state.get('description', '')
        else:
            msg = 'unknown cluster status: %s' % cluster_scaleout_state
            LOG.error(msg)
            scale_out_progress['status'] = 'operate-failed'
            scale_out_progress['progress'] = 5
            scale_out_progress['messages'] = msg

        LOG.info('magnum scale out progress: %s' % scale_out_progress)
        return scale_out_progress

    def update_progress_to_db(self):
        cluster_config = {
            'scale_out_progress': {'status': self.status,
                                   'progress': self.progress,
                                   'messages': self.messages}}
        LOG.info('update scale out progress: %s' % cluster_config)
        db_api.update_cluster_config(
            self.req.context, self.cluster_id, cluster_config)
        update_status_value = []
        for host_id, status in self.host_status_meta.items():
            target_status = {'target': 'openpalette', 'host': host_id,
                             'progress': self.progress, 'type': 'life_cycle',
                             'status': status, 'messages': self.messages}
            update_status_value.append(target_status)
        if update_status_value:
            api_cmn.set_host_target_status(update_status_value)

    def get_used_image_id(self):
        deploy_versions = self.excel_data.get('global_version_info', [])
        image_id = deploy_versions[0].get(
            'os_image_id', '') if deploy_versions else ''
        # 3rdparty-IaaS scenario
        if self.tcf_scenario_id not in ('5', '6', '3') and not image_id:
            targets = db_api.target_get(self.req.context, name='os')
            os_target_id = targets[0]['id']
            os_version = api_cmn.get_cluster_version(
                self.req.context, self.cluster_id, os_target_id)
            if not os_version:
                raise Exception('no os version in use')
            image_id = op_cmn.get_image_id(
                self.req, os_version, self.paas_project)
        LOG.info('image_id used for scale out: %s' % image_id)
        return image_id

    def clean_residual_config(self):
        try:
            if self.created_flavor:
                op_cmn.delete_unused_flavor_in_nova(
                    self.req, self.created_flavor)
                op_cmn.update_flavor_to_db(self.req, self.cluster_id,
                                           self.created_flavor, mode='delete')
        except Exception as e:
            msg = 'clean residual config failed, please clean manually'
            LOG.exception('msg: %s  exception: %s' %
                          (msg, utils.exception_to_str(e)))

    def update_config_after_scale_out(self):
        LOG.info('update config after scale out')
        self.update_paas_nodes()

    def update_paas_nodes(self):
        excel_nodes = self.excel_data.get('nodes', [])
        paas_version = self.get_paas_version_from_task_info(self.req,
                                                            self.task_id)
        op_cmn.update_paas_nodes_info_to_db(
            self.req, self.paas_uuid, excel_nodes, paas_version,
            self.cosmos_client)

    @staticmethod
    def get_paas_version_from_task_info(req, task_id):
        versions = db_api.get_task_info(req.context, task_id). \
            get('add_info', {}).get('versions', [])
        LOG.info('versions for update paas nodes info to db: %s' % versions)
        for version_info in versions:
            if version_info.get('target') == 'openpalette':
                version_name = version_info.get('name')
                version = db_api.get_version_by_name(req.context,
                                                     version_name)
                if not isinstance(version, dict):
                    setattr(version, 'patch_ids',
                            version_info.get('patch_ids', {''}))
                LOG.info('get openpalette version from task '
                         'info for openpalette scale out: %s' % version)
                return version
