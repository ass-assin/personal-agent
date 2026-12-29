# flake8: noqa
import time
import io
import json
from typing import Any, cast
from http.client import HTTPResponse

from paas_lcm.common import constant
from paas_lcm.infra.client.client import BaseClient
from paas_lcm.common import utils
from paas_lcm.common import time as cmn_time
from oslo_log import log as logging
from oslo_serialization import jsonutils
from paas_lcm.exception import cosmosclient as exception
from paas_lcm.common import exception as daisy_exception
from retrying import retry
from requests import models
import ipaddress

import http
import http.client as httplib
http_status = http.HTTPStatus

wait_fixed = 5
stop_max_attempt_number = 10
DUPLICATE_RETRY_TIMEOUT = 60 * 4
LOG: logging.BaseLoggerAdapter = logging.getLogger(__name__)


def _cosmos_retry_exception(exc, method=''):
    exception_messages = [
        (httplib.BadStatusLine, "ClientBadStatusLine error. Retrying...", lambda e, m: True),
        (daisy_exception.ServiceUnavailable, "ClientServiceUnavailable error. Retrying...", lambda e, m: True),
        (daisy_exception.UnexpectedStatus, "ClientUnexpectedStatus error. Retrying...", lambda e, m: True),
        (daisy_exception.ClientConnectionError, "ClientClientConnectionError error. Retrying...", lambda e, m: True),
        (daisy_exception.ServerError, "Clientget method ServerError error. Retrying...", lambda e, m: m == 'GET')
    ]

    for exception_type, message, condition in exception_messages:
        if isinstance(exc, exception_type) and condition(exc, method):
            LOG.warn(message)
            return True

    return False


def cosmos_request_wrapper(func):
    def wrapper(self, method, url, **kwargs):
        if getattr(self, 'disable_retry', False):
            return func(self, method, url, **kwargs)

        retry_times = 0
        for i in range(stop_max_attempt_number):
            try:
                retry_times += 1
                return func(self, method, url, **kwargs)
            except Exception as err:
                err_msg = utils.exception_to_str(err)
                if not _cosmos_retry_exception(err, method) or \
                        retry_times >= stop_max_attempt_number:
                    raise err.__class__(err_msg)
                LOG.warn('call cosmos(method: %s, url: %s) with err: %s, '
                         'retry times: %s' % (method, url, err, retry_times))
                time.sleep(wait_fixed)
        raise Exception('call cosmos(method: %s, url: %s) with '
                        'unknown err' % (method, url))
    return wrapper


class CosmosClient(BaseClient):
    DEFAULT_PORT = 2500
    ROUTER = {
        'create_uuid': {
            'method': 'POST', 'url': '/api/v1/paas'},
        'list_openpalette': {
            'method': 'GET', 'url': '/api/v1/paas'},
        'deploy_prepare': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/installation/preparing'},
        'prepare_progress': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/installation/preparing'},
        'deploy_check': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/installation/before-checking'},
        'check_progress': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/installation/before-checking'},
        'deploy': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/installation/doing'},
        'deploy_progress': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/installation/doing'},
        'scale_out_env_check': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/scaleout/before-checking'},
        'get_scale_out_env_check': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/scaleout/before-checking'},
        'scale_out_template_check': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/scaleout/template-checking'},
        'get_scale_out_template_check': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/scaleout/template-checking'},
        'scale_out_after_check': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/scaleout/after-checking'},
        'get_scale_out_after_check': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/scaleout/after-checking'},
        'scaleout_rollback_post_process': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/scaleout/post_rollback_task/doing'},
        'get_scaleout_rollback_post_process_progress': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/scaleout/post_rollback_task/doing'},
        'scale_out': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/scaleout/doing'},
        'scale_out_progress': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/scaleout/doing'},
        'scale_in': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/scaleout/deleting'},
        'scale_in_progress': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/scaleout/deleting'},
        'openpalette_post_task': {
            'method': 'POST',
            'url':
                '/api/v1/paas/{paas_uuid}/installation/openpalette_post_task'
        },
        'get_openpalette_post_task': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/installation/get_openpalette_post_task'  # noqa
        },
        'clean_up': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/scaleout/cleanup'
        },
        'clean_up_progress': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/scaleout/cleanup'
        },
        'minion_replace': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/recover/doing'},
        'minion_replace_progress': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/recover/doing'},
        'controller_replace': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/recover/doing'
        },
        'node_replace': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/recover/doing'
        },
        'update_uuid': {
            'method': 'PUT',
            'url': '/api/v1/paas/{paas_uuid}/node/{uuid}'
        },
        'node_info': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/node/{node_uuid}'
        },
        'nodes_info': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/nodes'
        },
        'change_external_vip': {
            'method': 'PUT',
            'url': '/api/v1/paas/{paas_uuid}/cfg/updating'
        },
        'query_external_vip': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/cfg/updating'
        },
        'check_deployed_paas_status': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/installation/after-checking'
        },
        'get_deployed_paas_status': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/installation/after-checking'
        },
        'get_version': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/version'
        },
        'uninstall_paas': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/uninstallation/doing'
        },
        'get_uninstall_progress': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/uninstallation/doing'
        },
        'zenap_msb_router_port': {
            'method': 'PUT',
            'url': '/api/v1/paas/{paas_uuid}/cfg/updating'
        },
        'query_zenap_msb_router_port': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/cfg/updating'
        },
        'check_before_destroy': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/deletion/before-checking'
        },
        'destroy': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/deletion/doing'
        },
        'destroy_progress': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/deletion/doing'
        },
        'import_workgroups': {
            'method': 'PUT',
            'url': '/api/v1/paas/{paas_uuid}/workgroups/import'
        },
        'export_workgroups': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/workgroups/export'
        },
        'list_workgroup': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/workgroups'
        },
        'get_workgroup_detail': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/workgroup/{group_name}'
        },
        'create_workgroup': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/workgroup'
        },
        'delete_workgroup': {
            'method': 'DELETE',
            'url': '/api/v1/paas/{paas_uuid}/workgroup/{group_name}'
        },
        'modify_workgroup': {
            'method': 'PATCH',
            'url': '/api/v1/paas/{paas_uuid}/workgroup/{group_name}/action'
        },
        'set_workgroup_action': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/workgroup/action'
        },
        'query_user_params_for_recover_paas': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/recover/user_params'
        },
        'do_upgrade_prepare': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/upgradation/preparing'
        },
        'get_workgroup_upgrade_prepare_result': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/upgradation/workgroup/preparing'
        },
        'do_upgrade_before_checking': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/upgradation/before-checking'
        },
        'get_upgrade_before_checking_result': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/upgradation/before-checking'
        },
        'get_workgroup_upgrade_before_checking_result': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/upgradation/workgroup/'
                   'before-checking'
        },
        'do_post_upgrade_checking': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/upgradation/after-checking'
        },
        'get_upgrade_checking': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/upgradation/after-checking'
        },
        'get_post_upgrade_checking_result': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/upgradation/workgroup/'
                   'after-checking'
        },
        'get_after_major_os_upgrade_checking': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/upgradation/workgroup/before-checking'
        },
        # 独立重启任务的重启后检查接口
        'do_reboot_checking': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/reboot/after-checking'
        },
        'get_reboot_checking_result': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/reboot/after-checking'
        },
        'whole_system_upgrade': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/upgradation/doing'
        },
        'get_whole_system_upgrade_results': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/upgradation/doing'
        },
        'upgrade': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/upgradation/workgroup/doing'
        },
        'rollback': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/rollback/workgroup/doing'
        },
        'get_upgrade_results': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/upgradation/workgroup/doing'
        },
        'get_rollback_results': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/rollback/workgroup/doing'
        },
        'get_template_data': {
            'method': 'POST',
            'url':
                '/api/v1/paas/{paas_uuid}/recover/'
                'reverse-build-template-data'
        },
        'get_template_data_progress': {
            'method': 'GET',
            'url':
                '/api/v1/paas/{paas_uuid}/recover/'
                'reverse-build-template-data'
        },
        'get_advanced_upgrade_prepare_result': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/upgradation/preparing'
        },
        'set_statefulset': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/workgroups/statefulset'
        },
        'get_statefulset': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/workgroups/statefulset'
        },
        'import_upgrade_groups': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/upgrade_groups/import'
        },
        'get_import_upgrade_groups_detail': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/upgrade_groups/import'
        },
        'get_upgrade_groups': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/upgrade_groups'
        },
        'deal_wh': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/nodes/sudo_whitelist'
        },
        'get_wh_result': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/nodes/sudo_whitelist/{session_id}'
        },
        'update_node_hostname': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/nodes/update_hostname'
        },
        'get_update_hostname_status': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/nodes/update_hostname_status'
        },
        'do_post_rollback_check': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/upgradation/rollback'
                   '/after-checking'
        },
        'get_post_rollback_check_result': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/upgradation/rollback'
                   '/after-checking'
        },
        'get_wg_post_rollback_check_result': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/upgradation/rollback'
                   '/workgroup/after-checking'
        },
        "set_failed_cie_hosts": {
            "method": "POST",
            "url": "/api/v1/paas/{paas_uuid}/upgradation"
                   "/workgroup/failed_cie_hosts"
        },
        "get_failed_cie_hosts": {
            "method": "GET",
            "url": "/api/v1/paas/{paas_uuid}/upgradation"
                   "/workgroup/failed_cie_hosts"
        },
        "set_failed_hosts": {
            "method": "POST",
            "url": "/api/v1/paas/{paas_uuid}/upgradation/workgroup/failed_hosts"
        },
        "get_failed_hosts": {
            "method": "GET",
            "url": "/api/v1/paas/{paas_uuid}/upgradation/workgroup/failed_hosts"
        },
        "paas_resource_cleanup": {
            "method": "POST",
            "url": "/api/v1/paas/{paas_uuid}/resource/config/cleanup"
        },
        "paas_resource_cleanup_progress": {
            "method": "GET",
            "url": "/api/v1/paas/{paas_uuid}/resource/config/cleanup"
        },
        'reconstruction': {
            "method": "POST",
            "url": '/api/v1/paas/{paas_uuid}/templates/reconstruction'
        },
        'get_reconstruction_progress': {
            "method": "GET",
            "url": '/api/v1/paas/{paas_uuid}/templates/reconstruction'
        },
        'get_paas_template': {
            "method": "GET",
            "url": '/api/v1/paas/{paas_uuid}/templates/{template_name}'
        },
        'get_paas_capabilities': {
            "method": "GET",
            "url": '/api/v1/paas/{paas_uuid}/capabilities'
        },
        'batch_patch_nodes_id': {
            "method": "PUT",
            "url": '/api/v1/paas/{paas_uuid}/nodes/serverid'
        },
        'whole_system_rollback': {
            "method": "POST",
            "url": '/api/v1/paas/{paas_uuid}/upgradation/rollback'
        },
        'get_whole_system_rollback_reulst': {
            "method": "GET",
            "url": '/api/v1/paas/{paas_uuid}/upgradation/rollback'
        },
        'mark_replace_hosts': {
             "method": "PUT",
             "url": '/api/v1/paas/{paas_uuid}/recover/mark_replace_hosts'
        },
        'set_system_maintenance_mode': {
            'method': 'PUT',
            'url': '/api/v1/paas/{paas_uuid}/system_maintenance_mode'
        },
        'get_system_maintenance_mode': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/system_maintenance_mode'
        },
        'notify_network_modify_complete': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/config/modify-template-complete'
        },
        'etcd_sharding_before_check': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/etcd-split/cluster/before-checking'
        },
        'get_etcd_sharding_before_check': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/etcd-split/cluster/before-checking'
        },
        'etcd_sharding_prepare': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/etcd-split/cluster/preparing'
        },
        'get_etcd_sharding_prepare': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/etcd-split/cluster/preparing'
        },
        'etcd_sharding_do': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/etcd-split/cluster/doing'
        },
        'get_etcd_sharding_do': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/etcd-split/cluster/doing'
        },
        'query_ntp_and_timezone_config': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/config/cluster/ntp_and_timezone_config'
        },
        'update_ntp_and_timezone_config': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/config/cluster/ntp_and_timezone_config'
        },
        'etcd_sharding_rollback': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/etcd-split/cluster/rollback'
        },
        'get_etcd_sharding_rollback': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/etcd-split/cluster/rollback'
        },
        'get_paas_config': {
            'method': 'GET',
            'url': '/api/v1/paas/{paas_uuid}/config/cluster/{param_name}'
        }
    }

    def __init__(self, host, port=None, key_file=None, cert_file=None,
                 timeout=60, use_ssl=True, insecure=True,
                 configure_via_auth=False, identity_headers=None,
                 paas_uuid=None, disable_retry=False, **kwargs):
        self.identity_headers = identity_headers
        self.paas_uuid = paas_uuid
        self.global_request_id = kwargs.get('global_request_id', '')
        self.disable_retry = disable_retry
        BaseClient.__init__(self, host=host, port=port, timeout=timeout,
                            use_ssl=use_ssl, key_file=key_file,
                            cert_file=cert_file, insecure=insecure,
                            configure_via_auth=configure_via_auth)
        self.openpalette_url_map = {
            'management_plane': {
                'doing': ('/api/v1/paas/{paas_uuid}/upgradation/batch/'
                          'management/{action}')
            },
            'minion_plane': {
                'doing': ('/api/v1/paas/{paas_uuid}/upgradation/batch/'
                          'minion/{action}')
            },
            'normal_rollback': {
                'rollback': ('/api/v1/paas/{paas_uuid}/upgradation/batch/'
                             '{action}')
            },
            'default': '/api/v1/paas/{paas_uuid}/upgradation/{action}',
        }
        self.thirdpkg_url_map = {
            'rollback': '/api/v1/paas/{paas_uuid}/upgradation/thirdpkg/doing',
            'reboot': '/api/v1/paas/{paas_uuid}/upgradation/os/{action}',
            'default': '/api/v1/paas/{paas_uuid}/upgradation/thirdpkg/{action}'
        }

    def get_paas_url(self, action, target, paas_uuid, task_type=None):
        url_map = {
            'os': '/api/v1/paas/{paas_uuid}/upgradation/os/{action}',
            'openpalette':
                self.openpalette_url_map.get(
                    task_type, {}).get(action)  # type: ignore
                or self.openpalette_url_map['default'],
            'thirdpkg':
                self.thirdpkg_url_map.get(action)
                or self.thirdpkg_url_map['default']
        }

        url = url_map[target]
        return url.format(paas_uuid=paas_uuid, action=action)

    @staticmethod
    def get_headers(token_id):
        return {
            'User-Agent': 'python-client',
            'content-type': 'application/json',
            'Accept': 'application/json',
            'X-Auth-Token': token_id
        }

    def get_openpalette_info(self, token_id, paas_uuid=None):
        headers = self.get_headers(token_id)
        url = '/api/v1/paas'
        if paas_uuid:
            url = '%s/%s' % (url, paas_uuid)
        try:
            LOG.info('get paas info, url: %s' % url)
            res = self.do_request('GET', url, headers=headers)
            return jsonutils.loads(res.read())
        except Exception as e:
            msg = 'failed to get openpalette info, err: %s, url: %s' \
                  % (e, url)
            LOG.error(msg)
            raise Exception(msg)

    def is_support_report_log_for_cosmos(self):
        resp = self.get_paas_capabilities()
        return resp.get("scaleout", {}).get("log_report", False)

    def get_paas_upgrade_progress(self, token_id, action, params):
        headers = self.get_headers(token_id)
        url = self.get_paas_url(
            action, params['target'],
            params['paas_uuid'],
            params.get('type')
        )
        try:
            if params['target'] == 'thirdpkg':
                if action == 'preparing':
                    res = self.do_request(
                        'GET', url, headers=headers,
                        params={'pkg_name': params['version_name']})
                elif (params.get('action_parent', '') == 'rollback'
                        or action == 'rollback'):
                    res = self.do_request(
                        'GET', url, headers=headers,
                        params={'action': 'rollback',
                                'pkg_name': params['version_name']})
                elif action == 'reboot':
                    res = self.do_request('GET', url, headers=headers)
                else:
                    res = self.do_request(
                        'GET', url, headers=headers,
                        params={'action': 'upgrade',
                                'pkg_name': params['version_name']})
            else:
                res = self.do_request('GET', url, headers=headers)
            return jsonutils.loads(res.read())
        except Exception as e:
            msg = ('failed to query progress, err: %s, url: %s, params: %s'
                   % (e, url, params))
            LOG.error(msg)
            raise Exception('query progress from cosmos, '
                            'url: %s, retrying' % url)

    def paas_upgrade(self, token_id, action, body, params,
                     task_id=None, ip=None):
        headers = self.get_headers(token_id)
        url = self.get_paas_url(
            action, params['target'],
            params['paas_uuid'],
            params.get('type')
        )
        query = {}
        if task_id and ip:
            query = {'transaction_id': f"{task_id}",
                     'log_server': utils.join_ip_port(ip, constant.LOG_SERVER_PORT)}
            LOG.info('openpalette upgrade query param: %s' % query)
        try:
            LOG.info('call cosmos api, url: %s, body: %s' % (url, body))
            res = self.do_request(
                'POST', url, headers=headers, body=jsonutils.dumps(body),
                params=query)
            return jsonutils.loads(res.read())
        except Exception as e:
            msg = 'failed to call cosmos api: %s' % e
            LOG.error(msg)
            raise Exception(msg)

    def get_k8s_clusters(self, token_id, paas_uuid, tenant_id='admin'):
        headers = self.get_headers(token_id)
        url = '/api/v1/paas/{0}/clusterworker/v1/tenants/{1}/clusters'.\
            format(paas_uuid, tenant_id)
        try:
            res = self.do_request('GET', url, headers=headers)
            return jsonutils.loads(res.read())
        except Exception as e:
            msg = 'failed to get k8s clusters, err: %s, url: %s' \
                  % (e, url)
            LOG.error(msg)
            raise Exception(msg)

    def cancel_minion_upgrade(self, token_id, paas_uuid, body):
        headers = self.get_headers(token_id)
        url = ('/api/v1/paas/{paas_uuid}/upgradation/batch/'
               'minion/cancel'.format(paas_uuid=paas_uuid))
        try:
            LOG.info('cancel_minion_upgrade, url: %s, body: %s' % (url, body))
            res = self.do_request('POST', url, headers=headers,
                                  body=jsonutils.dumps(body))
            return jsonutils.loads(res.read())
        except Exception as e:
            msg = 'cancel minion upgrade failed: %s' % e
            LOG.error(msg)
            raise Exception(msg)

    @cosmos_request_wrapper
    def do_request(self, method: str, action: str, **kwargs: Any) -> HTTPResponse:
        try:
            kwargs['headers'] = kwargs.get('headers', {})
            kwargs['headers'].update({
                'User-Agent': 'python-client',
                'content-type': 'application/json',
                'Accept': 'application/json',
            })
            kwargs['headers'].update(self.identity_headers or {})
            if self.global_request_id:
                kwargs['headers'].update(
                    {'X-OPENSTACK-REQUEST-ID': self.global_request_id})
            res = cast(HTTPResponse, super(CosmosClient, self).do_request(method, action, **kwargs))
            protocol = "https" if self.use_ssl else "http"
            msg = f"cosmos request {method} {protocol}://{self._join_host_port()}{action}, "\
                f"response {res.status} {res.reason}"
            LOG.info(msg)
        except daisy_exception.NotFound:
            msg = ('failed to call cosmos api, err: not found, host: %s, port: %s, '
                   'url: %s' % (self.host, self.port, action))
            LOG.error(msg)
            raise
        except Exception as exc:
            msg = ('failed to call cosmos api, err: %s, host: %s, port: %s, '
                   'url: %s' % (exc, self.host, self.port, action))
            LOG.exception(msg)
            err_msg = utils.exception_to_str(exc)
            raise exc.__class__(err_msg)
        return res

    def do_request_ex(self, func, fmt_kwargs, **kwargs):
        method, url = self.parse_func_by_router(func, fmt_kwargs)
        LOG.info('do request cosmos, method: %s, url: %s' % (method, url))
        res = self.do_request(method, url, **kwargs)
        return res.read()

    def create_openpalette_uuid(self, paas_name):
        body = {"name": paas_name}
        res = self.do_request_ex('create_uuid', None,
                                 body=jsonutils.dumps(body))
        return jsonutils.loads(res) if res else {}

    def mark_replace_hosts(self, body):
        capabilities = self.get_paas_capabilities()
        if not capabilities or not capabilities.get("node_replace", {}).get("mark_replace_hosts", False):
            LOG.warning("no found paas capabilities, %s" % capabilities)
            return {}
        LOG.info("mark_replace_hosts, body: %s" % body)
        res = self.do_request_ex('mark_replace_hosts', {'paas_uuid': self.paas_uuid},
                                    body=jsonutils.dumps(body))
        return jsonutils.loads(res) if res else {}

    def prepare_openpalette_deploy(self, paas_uuid, body):
        res = self.do_request_ex('deploy_prepare', {'paas_uuid': paas_uuid},
                                 body=jsonutils.dumps(body))
        return jsonutils.loads(res) if res else {}

    def get_deploy_prepare_progress(self, paas_uuid):
        res = self.do_request_ex('prepare_progress', {'paas_uuid': paas_uuid})
        return jsonutils.loads(res) if res else {}

    def check_openpalette_deploy(self, paas_uuid, body):
        res = self.do_request_ex('deploy_check', {'paas_uuid': paas_uuid},
                                 body=jsonutils.dumps(body))
        return jsonutils.loads(res) if res else {}

    def get_deploy_check_progress(self, paas_uuid):
        res = self.do_request_ex('check_progress', {'paas_uuid': paas_uuid})
        return jsonutils.loads(res) if res else {}

    def deploy_openpalette(self, paas_uuid, body):
        res = self.do_request_ex('deploy', {'paas_uuid': paas_uuid},
                                 body=jsonutils.dumps(body))
        return jsonutils.loads(res) if res else {}

    def get_deploy_progress(self, paas_uuid):
        res = self.do_request_ex('deploy_progress', {'paas_uuid': paas_uuid})
        return jsonutils.loads(res) if res else {}

    def list_openpalette(self):
        res = self.do_request_ex('list_openpalette', None)
        return jsonutils.loads(res) if res else []

    def pre_scale_out_check(self, paas_uuid, body=None):
        kwargs = {}
        if body:
            kwargs['body'] = jsonutils.dumps(body)
        res = self.do_request_ex(
            'scale_out_env_check', {'paas_uuid': paas_uuid},
            **kwargs)
        return jsonutils.loads(res) if res else {}

    def scaleout_rollback_post_process(self, paas_uuid: str,
                                       body: dict) -> dict:
        res = self.do_request_ex('scaleout_rollback_post_process', {'paas_uuid': self.paas_uuid},
                            body=jsonutils.dumps(body))
        return jsonutils.loads(res) if res else {}

    def get_scaleout_rollback_post_process_progress(self,
                                                    paas_uuid: str) -> dict:
        res = self.do_request_ex('get_scaleout_rollback_post_process_progress',
                                 {'paas_uuid': paas_uuid})
        return jsonutils.loads(res) if res else {}

    def get_pre_scale_out_check_progress(self, paas_uuid):
        res = self.do_request_ex('get_scale_out_env_check',
                                 {'paas_uuid': paas_uuid})
        return jsonutils.loads(res) if res else {}

    def start_scale_out_template_check(self, paas_file_name: str, data_paras: dict,
                                       file_stream: io.BytesIO, params: dict| None=None) -> dict:
        fmt_kwargs = {'paas_uuid': self.paas_uuid}
        files = {"language": (None, data_paras.get("language", "zh"),
                              "text/plain"),
                 "data": (None, json.dumps(data_paras), "application/json"),
                 "file": (paas_file_name, file_stream.read(),
                          "application/vnd.ms-excel")}
        form_fields = [models.RequestField.from_tuples(name, val)
                       for name, val in files.items()]
        body, content_type = models.encode_multipart_formdata(form_fields)
        reader = io.BytesIO(body)
        headers = {"Content-Type": content_type}

        method, url = self.parse_func_by_router("scale_out_template_check",
                                                fmt_kwargs)
        if params and self.is_support_report_log_for_cosmos():
            LOG.info(f"start_scale_out_template_check, params: {params}")
            res = self.do_request_upload_file(
                method, url, headers=headers, body=reader, params=params)
        else:
            LOG.info(f"start_scale_out_template_check, without params")
            res = self.do_request_upload_file(
                method, url, headers=headers, body=reader)
        return jsonutils.loads(res.read()) if res else {}

    def start_scale_out_template_check_by_json(self, body: dict, params: dict | None=None) -> dict:
        method, url = self.parse_func_by_router(
            'scale_out_template_check', {'paas_uuid': self.paas_uuid})
        # cosmos 要求 JSON 请求方式显式携带 Content-Type: application/json
        kwargs: dict = {'body': jsonutils.dumps(body),
                        'headers': {'Content-Type': 'application/json'}}
        if params and self.is_support_report_log_for_cosmos():
            kwargs['params'] = params
        LOG.info('start scale out template check by json, url: %s', url)
        res = self.do_request(method, url, **kwargs)
        return jsonutils.loads(res.read()) if res else {}

    def get_scale_out_template_check_result(self):
        res = self.do_request_ex('get_scale_out_template_check',
                                 {'paas_uuid': self.paas_uuid})
        return jsonutils.loads(res) if res else {}

    def start_scale_out_env_check(self, body, params=None):
        if params and self.is_support_report_log_for_cosmos():
            LOG.info(f"start_scale_out_env_check, params: {params}")
            res = self.do_request_ex('scale_out_env_check',
                                 {'paas_uuid': self.paas_uuid},
                                 body=jsonutils.dumps(body), params=params)
        else:
            LOG.info(f"start_scale_out_env_check, without params")
            res = self.do_request_ex('scale_out_env_check',
                                 {'paas_uuid': self.paas_uuid},
                                 body=jsonutils.dumps(body))
        return jsonutils.loads(res) if res else {}

    def get_scale_out_env_check_result(self):
        res = self.do_request_ex('get_scale_out_env_check',
                                 {'paas_uuid': self.paas_uuid})
        return jsonutils.loads(res) if res else {}

    def start_scale_out_after_check(self, body, params=None):
        if self.is_support_report_log_for_cosmos():
            res = self.do_request_ex('scale_out_after_check',
                                 {'paas_uuid': self.paas_uuid},
                                 body=jsonutils.dumps(body), params=params)
        else:
            res = self.do_request_ex('scale_out_after_check',
                                 {'paas_uuid': self.paas_uuid},
                                 body=jsonutils.dumps(body))
        return jsonutils.loads(res) if res else {}

    def get_scale_out_after_check_result(self):
        res = self.do_request_ex('get_scale_out_after_check',
                                 {'paas_uuid': self.paas_uuid})
        return jsonutils.loads(res) if res else {}

    def scale_out_openpalette(self, body, params=None):
        if self.is_support_report_log_for_cosmos():
            res = self.do_request_ex('scale_out', {'paas_uuid': self.paas_uuid},
                                 body=jsonutils.dumps(body), params=params)
        else:
            res = self.do_request_ex('scale_out', {'paas_uuid': self.paas_uuid},
                                 body=jsonutils.dumps(body))
        return jsonutils.loads(res) if res else {}

    def scale_out_progress(self):
        res = self.do_request_ex(
            'scale_out_progress', {'paas_uuid': self.paas_uuid})
        return jsonutils.loads(res) if res else {}

    def scale_in_openpalette(self, paas_uuid, body):
        res = self.do_request_ex('scale_in', {'paas_uuid': paas_uuid},
                                 body=jsonutils.dumps(body))
        return jsonutils.loads(res) if res else {}

    def scale_in_progress(self, paas_uuid):
        res = self.do_request_ex('scale_in_progress', {'paas_uuid': paas_uuid})
        return jsonutils.loads(res) if res else {}

    def openpalette_post_task(self, paas_uuid, body):
        res = self.do_request_ex('openpalette_post_task',
                                 {'paas_uuid': paas_uuid},
                                 body=jsonutils.dumps(body))
        return jsonutils.loads(res) if res else {}

    def get_openpalette_post_task_results(self, paas_uuid, body):
        res = self.do_request_ex('get_openpalette_post_task',
                                 {'paas_uuid': paas_uuid},
                                 body=jsonutils.dumps(body))
        return jsonutils.loads(res) if res else {}

    def clean_up_openpalette(self, paas_uuid, body):
        res = self.do_request_ex('clean_up', {'paas_uuid': paas_uuid},
                                 body=jsonutils.dumps(body))
        return jsonutils.loads(res) if res else {}

    def clean_up_progress(self, paas_uuid):
        res = self.do_request_ex('clean_up_progress', {'paas_uuid': paas_uuid})
        return jsonutils.loads(res) if res else {}

    def minion_replace(self, paas_uuid, body):
        res = self.do_request_ex('minion_replace', {'paas_uuid': paas_uuid},
                                 body=jsonutils.dumps(body))
        return res

    def get_replace_progress(self, paas_uuid):
        res = self.do_request_ex('minion_replace_progress',
                                 {'paas_uuid': paas_uuid})
        return jsonutils.loads(res) if res else {}

    def controller_replace(self, paas_uuid, body):
        res = self.do_request_ex('controller_replace',
                                 {'paas_uuid': paas_uuid},
                                 body=jsonutils.dumps(body))
        return res

    def node_replace(self, paas_uuid, body, task_id):
        query = {"transaction_id": task_id}
        LOG.info(f"node_replace, task_id: {task_id}")
        res = self.do_request_ex('node_replace', {'paas_uuid': paas_uuid},
                                 body=jsonutils.dumps(body),
                                 params=query)
        return res

    def get_node_info(self, paas_uuid, node_uuid):
        res = self.do_request_ex(
            'node_info', {'paas_uuid': paas_uuid, 'node_uuid': node_uuid})
        return jsonutils.loads(res) if res else {}

    def get_nodes_info(self, paas_uuid):
        '''
        :param paas_uuid:
        :return:
        [
            {
                "cluster_name": "cluster1",
                "nodes": [
                    {
                        "uuid": "xxxxxxxxxxx",
                        "node_name": "minion1",
                        "hostname": "paas-minion-1",
                        "node_type": "Minion",
                        "ip": {"net_api": "192.168.10.23",
                               "net_api_v6": "ff::ff:ff:48AA:1A2B"},
                        "labels": {"test": "abc"},
                    }
                ]
            }
        ]
        '''
        res = self.do_request_ex(
            'nodes_info', {'paas_uuid': paas_uuid})
        return jsonutils.loads(res) if res else []

    def change_paas_external_vip(self, paas_uuid, vip_info):
        res = self.do_request_ex(
            'change_external_vip', {'paas_uuid': paas_uuid},
            body=jsonutils.dumps(vip_info))
        return jsonutils.loads(res) if res else []

    def query_change_paas_external_vip(self, paas_uuid):
        res = self.do_request_ex(
            'query_external_vip', {'paas_uuid': paas_uuid})
        return jsonutils.loads(res) if res else []

    def check_status_after_paas_install(self, paas_uuid, body=None):
        if body:
            res = self.do_request_ex('check_deployed_paas_status',
                                    {'paas_uuid': paas_uuid},
                                    body=jsonutils.dumps(body))
        else:
            res = self.do_request_ex('check_deployed_paas_status',
                                    {'paas_uuid': paas_uuid})
        return jsonutils.loads(res) if res else {}

    def get_status_after_paas_install(self, paas_uuid):
        try:
            res = self.do_request_ex('get_deployed_paas_status',
                                    {'paas_uuid': paas_uuid})
            return jsonutils.loads(res) if res else {}
        except daisy_exception.NotFound as e:
            LOG.warning(f"get status after install failed: {e}")
            return {}

    def get_version_after_install(self, paas_uuid):
        res = self.do_request_ex('get_version', {'paas_uuid': paas_uuid})
        return jsonutils.loads(res) if res else {}

    def start_uninstall_paas(self, paas_uuid):
        res = self.do_request_ex('uninstall_paas', {'paas_uuid': paas_uuid})
        return jsonutils.loads(res) if res else {}

    def get_uninstall_result(self, paas_uuid):
        res = self.do_request_ex('get_uninstall_progress',
                                 {'paas_uuid': paas_uuid})
        return jsonutils.loads(res) if res else {}

    def config_zenap_msb_router_port(self, paas_uuid, data):
        res = self.do_request_ex(
            'zenap_msb_router_port', {'paas_uuid': paas_uuid},
            body=jsonutils.dumps(data))
        return jsonutils.loads(res) if res else []

    def query_zenap_msb_router_port(self, paas_uuid):
        res = self.do_request_ex(
            'query_zenap_msb_router_port', {'paas_uuid': paas_uuid})
        return jsonutils.loads(res) if res else []

    def check_before_destroy(self, paas_uuid):
        res = self.do_request_ex('check_before_destroy',
                                 {'paas_uuid': paas_uuid})
        return jsonutils.loads(res) if res else {}

    def destroy(self, paas_uuid: str, body: dict | None = None) -> dict:
        if body:
            res = self.do_request_ex('destroy', {'paas_uuid': paas_uuid},
                                    body=jsonutils.dumps(body))
        else:
            # TCF6 cosmos not support request body
            res = self.do_request_ex('destroy',
                                    {'paas_uuid': paas_uuid})
        return jsonutils.loads(res) if res else {}

    def get_destroy_progress(self, paas_uuid):
        res = self.do_request_ex('destroy_progress',
                                 {'paas_uuid': paas_uuid})
        return jsonutils.loads(res) if res else {}

    def import_workgroups(self, paas_uuid, data, filename):
        fmt_kwargs = {'paas_uuid': paas_uuid}
        headers = {'Content-Type': 'text/plain'}
        res = self.do_file_upload(
            "import_workgroups", fmt_kwargs, headers, data, filename)
        response = res.read()
        res.close()
        return jsonutils.loads(response) if response else {}

    def export_workgroups(self, paas_uuid):
        fmt_kwargs = {'paas_uuid': paas_uuid}
        method, url = self.parse_func_by_router(
            "export_workgroups", fmt_kwargs)
        res = self.do_request(method, url)
        return res

    @retry(retry_on_exception=_cosmos_retry_exception, wait_fixed=5000,
           stop_max_attempt_number=10)
    def do_file_upload(self, func, fmt_kwargs, user_headers,
                       body, filename=None):
        headers = {
            'User-Agent': 'python-client',
            'Content-Type': 'application/octet-stream',
        }
        headers.update(user_headers)
        if filename:
            headers["Content-Disposition"] = \
                "attachment; filename={}".format(filename)
        method, url = self.parse_func_by_router(func, fmt_kwargs)
        return self.do_request_upload_file(
            method, url, headers=headers, body=body)

    def parse_func_by_router(self, func, fmt_kwargs):
        if not self.ROUTER.get(func):
            raise exception.RouteUnsupported('unsupported api: %s' % func)
        method = self.ROUTER[func]['method']
        url = self.ROUTER[func]['url']
        if fmt_kwargs:
            url = url.format(**fmt_kwargs)
        return method, url

    def list_workgroups(self, paas_uuid):
        res = self.do_request_ex('list_workgroup', {'paas_uuid': paas_uuid})
        return jsonutils.loads(res) if res else {}

    def get_workgroup_detail(self, paas_uuid, group_name):
        res = self.do_request_ex('get_workgroup_detail',
                                 {'paas_uuid': paas_uuid,
                                  'group_name': group_name})
        return jsonutils.loads(res) if res else {}

    def create_workgroup(self, paas_uuid, data):
        res = self.do_request_ex('create_workgroup',
                                 {'paas_uuid': paas_uuid},
                                 body=jsonutils.dumps(data))
        return jsonutils.loads(res) if res else {}

    def delete_workgroup(self, paas_uuid, group_name):
        res = self.do_request_ex('delete_workgroup',
                                 {'paas_uuid': paas_uuid,
                                  'group_name': group_name})
        return jsonutils.loads(res) if res else {}

    def modify_workgroup(self, paas_uuid, group_name, body):
        res = self.do_request_ex('modify_workgroup',
                                 {'paas_uuid': paas_uuid,
                                  'group_name': group_name},
                                 body=jsonutils.dumps(body))
        return jsonutils.loads(res) if res else {}

    def set_workgroup_action(self, paas_uuid, body):
        res = self.do_request_ex("set_workgroup_action",
                                 {'paas_uuid': paas_uuid},
                                 body=jsonutils.dumps(body))
        return jsonutils.loads(res) if res else {}

    def do_upgrade_prepare(self, body, params=None):
        res = self.do_request_ex("do_upgrade_prepare",
                                 {'paas_uuid': self.paas_uuid},
                                 body=jsonutils.dumps(body), params=params)
        return jsonutils.loads(res) if res else {}

    def get_workgroup_upgrade_prepare_result(self, paas_uuid):
        res = self.do_request_ex("get_workgroup_upgrade_prepare_result",
                                 {'paas_uuid': paas_uuid})
        return jsonutils.loads(res) if res else {}

    def do_upgrade_before_checking(self, body):
        res = self.do_request_ex("do_upgrade_before_checking",
                                 {'paas_uuid': self.paas_uuid},
                                 body=jsonutils.dumps(body))
        return jsonutils.loads(res) if res else {}

    @retry(wait_fixed=30 * 1000, stop_max_attempt_number=30)
    def get_upgrade_before_checking_result(self):
        res = self.do_request_ex(
            "get_upgrade_before_checking_result",
            {'paas_uuid': self.paas_uuid})
        return jsonutils.loads(res) if res else {}

    def query_user_params_for_recover_paas(self, paas_uuid, fault_host_name):
        LOG.info("begin call cosmos"
                 " query user params for recover paas interface,"
                 "paas_uuid: %s hostname: %s" % (paas_uuid, fault_host_name))
        res = self.do_request_ex("query_user_params_for_recover_paas",
                                 {'paas_uuid': paas_uuid},
                                 params={'hostname': fault_host_name})
        return jsonutils.loads(res) if res else {}

    @retry(wait_fixed=30 * 1000, stop_max_attempt_number=30)
    def get_workgroup_upgrade_before_checking_result(
            self, paas_uuid, params=None):
        res = self.do_request_ex(
            "get_workgroup_upgrade_before_checking_result",
            {'paas_uuid': paas_uuid}, params=params)
        return jsonutils.loads(res) if res else {}

    # Started by AICoder, pid:t34f3091f5ue3aa145b60b0cb0996c1073526c41
    def do_post_upgrade_checking(self, paas_uuid, body, params=None):
        res = self.do_request_ex("do_post_upgrade_checking",
                                 {'paas_uuid': paas_uuid},
                                 body=jsonutils.dumps(body), params=params)
        return jsonutils.loads(res) if res else {}

    def get_after_major_os_upgrade_checking_result(self, batch_id_list=None):
        params = None
        if batch_id_list:
            params = {'batch_id': ','.join(batch_id_list)}
        res = self.do_request_ex("get_after_major_os_upgrade_checking",
                                 {'paas_uuid': self.paas_uuid}, params=params)
        return jsonutils.loads(res) if res else {}

    def get_upgrade_checking(self, paas_uuid):
        res = self.do_request_ex("get_upgrade_checking",
                                 {'paas_uuid': paas_uuid})
        return jsonutils.loads(res) if res else {}

    def get_post_upgrade_checking_result(self, paas_uuid):
        res = self.do_request_ex("get_post_upgrade_checking_result",
                                 {'paas_uuid': paas_uuid})
        return jsonutils.loads(res) if res else {}

    def do_reboot_checking(self, body: dict) -> dict:
        """执行独立重启任务的重启后检查
        :param body: 请求体，包含检查参数
        :return: 检查任务响应（字典格式）
        """
        res = self.do_request_ex("do_reboot_checking",
                                 {'paas_uuid': self.paas_uuid},
                                 body=jsonutils.dumps(body))
        return jsonutils.loads(res) if res else {}

    def get_reboot_checking_result(self, params: dict | None = None) -> dict:
        """获取独立重启任务的重启后检查结果
        :param params: 可选查询参数
        :return: 检查结果（字典格式）
        """
        res = self.do_request_ex("get_reboot_checking_result",
                                 {'paas_uuid': self.paas_uuid}, params=params)
        return jsonutils.loads(res) if res else {}

    def upgrade(self, paas_uuid, body, params=None):
        uuid = paas_uuid if paas_uuid else self.paas_uuid
        res = self.do_request_ex("upgrade",
                                 {'paas_uuid': uuid},
                                 body=jsonutils.dumps(body),
                                 params=params
                                 )
        return jsonutils.loads(res) if res else {}

    def do_whole_system_upgrade(self, body, params=None):
        res = self.do_request_ex(
            "whole_system_upgrade", {'paas_uuid': self.paas_uuid},
            body=jsonutils.dumps(body), params=params)
        return jsonutils.loads(res) if res else {}

    def get_whole_system_upgrade_result(self):
        res = self.do_request_ex(
            "get_whole_system_upgrade_results", {'paas_uuid': self.paas_uuid})
        return jsonutils.loads(res) if res else {}

    def do_whole_system_rollback(self, body, params=None):
        res = self.do_request_ex(
            "whole_system_rollback", {'paas_uuid': self.paas_uuid},
            body=jsonutils.dumps(body), params=params)
        return jsonutils.loads(res) if res else {}

    def get_whole_system_rollback_result(self):
        res = self.do_request_ex(
            "get_whole_system_rollback_reulst",
            {'paas_uuid': self.paas_uuid})
        return jsonutils.loads(res) if res else {}

    def rollback(self, paas_uuid, body):
        res = self.do_request_ex("rollback",
                                 {'paas_uuid': paas_uuid},
                                 body=jsonutils.dumps(body))
        return jsonutils.loads(res) if res else {}

    def get_upgrade_results(self, paas_uuid):
        uuid = paas_uuid if paas_uuid else self.paas_uuid
        res = self.do_request_ex("get_upgrade_results",
                                 {'paas_uuid': uuid})
        return jsonutils.loads(res) if res else {}

    def get_rollback_results(self, paas_uuid):
        res = self.do_request_ex("get_rollback_results",
                                 {'paas_uuid': paas_uuid})
        return jsonutils.loads(res) if res else {}

    def update_uuid(self, paas_uuid, node_uuid, body):
        res = self.do_request_ex('update_uuid',
                                 {'paas_uuid': paas_uuid, 'uuid': node_uuid},
                                 body=jsonutils.dumps(body))
        return jsonutils.loads(res) if res else {}

    def get_template_data(self, paas_uuid, body):
        res = self.do_request_ex('get_template_data',
                                 {'paas_uuid': paas_uuid},
                                 body=jsonutils.dumps(body))
        return res

    def get_template_data_progress(self, paas_uuid):
        res = self.do_request_ex('get_template_data_progress',
                                 {'paas_uuid': paas_uuid})
        return jsonutils.loads(res) if res else {}

    def get_advanced_upgrade_prepare_result(self, paas_uuid=None):
        res = self.do_request_ex("get_advanced_upgrade_prepare_result",
                                 {'paas_uuid': self.paas_uuid or paas_uuid})
        return jsonutils.loads(res) if res else {}

    def set_statefulset(self, paas_uuid, body):
        res = self.do_request_ex('set_statefulset',
                                 {'paas_uuid': paas_uuid},
                                 body=jsonutils.dumps(body))
        return jsonutils.loads(res) if res else {}

    def get_statefulset(self, paas_uuid, query_filters):
        res = self.do_request_ex('get_statefulset',
                                 {'paas_uuid': paas_uuid},
                                 params={'sts_lock': query_filters.get(
                                     'sts_lock', '')})
        return jsonutils.loads(res) if res else {}

    def import_upgrade_groups(self, paas_uuid, data, filename):
        fmt_kwargs = {'paas_uuid': paas_uuid}
        headers = {'Content-Type': 'text/plain'}
        res = self.do_file_upload(
            "import_upgrade_groups", fmt_kwargs, headers, data, filename)
        response = res.read()
        res.close()
        return jsonutils.loads(response) if response else {}

    def get_import_upgrade_groups_detail(self, paas_uuid):
        res = self.do_request_ex('get_import_upgrade_groups_detail',
                                 {'paas_uuid': paas_uuid})
        return jsonutils.loads(res) if res else {}

    def get_upgrade_groups(self, paas_uuid, batch_id_list=None):
        params = None
        if batch_id_list:
            params = {'batch_id': ','.join(batch_id_list)}
        res = self.do_request_ex(
            'get_upgrade_groups', {'paas_uuid': paas_uuid},
            params=params)

        return jsonutils.loads(res) if res else {}

    @retry(wait_fixed=30 * 1000, stop_max_attempt_number=30)
    def get_upgrade_groups_before_checking_result(self, paas_uuid,
                                                  batch_id_list):
        res = self.do_request_ex(
            "get_workgroup_upgrade_before_checking_result",
            {'paas_uuid': paas_uuid},
            params={'batch_id': ','.join(batch_id_list)})
        return jsonutils.loads(res) if res else {}

    def get_workgroup_upgrade_prepare_result_with_batch_id(self, paas_uuid,
                                                           batch_id_list):
        res = self.do_request_ex(
            "get_workgroup_upgrade_prepare_result",
            {'paas_uuid': paas_uuid},
            params={'batch_id': ','.join(batch_id_list)})
        return jsonutils.loads(res) if res else {}

    def get_post_upgrade_checking_result_with_batch_id(self, paas_uuid,
                                                       batch_id_list):
        res = self.do_request_ex(
            "get_post_upgrade_checking_result",
            {'paas_uuid': paas_uuid},
            params={'batch_id': ','.join(batch_id_list)})
        return jsonutils.loads(res) if res else {}

    def get_upgrade_results_with_batch_id(self, paas_uuid, batch_id_list):
        uuid = paas_uuid if paas_uuid else self.paas_uuid
        res = self.do_request_ex(
            "get_upgrade_results",
            {'paas_uuid': uuid},
            params={'batch_id': ','.join(batch_id_list)})
        return jsonutils.loads(res) if res else {}

    def get_rollback_results_with_batch_id(self, paas_uuid, batch_id_list):
        res = self.do_request_ex(
            "get_rollback_results",
            {'paas_uuid': paas_uuid},
            params={'batch_id': ','.join(batch_id_list)})
        return jsonutils.loads(res) if res else {}

    def deal_wh(self, paas_uuid, body):
        res = self.do_request_ex(
            'deal_wh', {'paas_uuid': paas_uuid}, body=jsonutils.dumps(body))
        return jsonutils.loads(res) if res else {}

    def get_wh_deal_result(self, paas_uuid, session_id):
        res = self.do_request_ex(
            'get_wh_result',
            {'paas_uuid': paas_uuid, "session_id": session_id})
        return jsonutils.loads(res) if res else {}

    def update_node_hostname(self, paas_uuid, body):
        res = self.do_request_ex(
            'update_node_hostname', {'paas_uuid': paas_uuid},
            body=jsonutils.dumps(body))
        return jsonutils.loads(res) if res else {}

    def get_update_hostname_status(self, paas_uuid, body):
        res = self.do_request_ex(
            'get_update_hostname_status',
            {'paas_uuid': paas_uuid}, body=jsonutils.dumps(body))
        return jsonutils.loads(res) if res else {}

    def do_post_rollback_check(self, paas_uuid, body, params=None):
        res = self.do_request_ex(
            'do_post_rollback_check',
            {'paas_uuid': paas_uuid}, body=jsonutils.dumps(body), params=params)
        return jsonutils.loads(res) if res else {}

    def get_post_rollback_check_result(self, paas_uuid, batch_id_list=None):
        params = None
        if batch_id_list:
            params = {'batch_id': ','.join(batch_id_list)}
        res = self.do_request_ex(
            'get_post_rollback_check_result',
            {'paas_uuid': paas_uuid}, params=params)
        return jsonutils.loads(res) if res else {}

    def get_workgroup_post_rollback_check_result(
            self, paas_uuid, batch_id_list=None):
        params = None
        if batch_id_list:
            params = {'batch_id': ','.join(batch_id_list)}
        res = self.do_request_ex(
            'get_wg_post_rollback_check_result',
            {'paas_uuid': paas_uuid}, params=params)
        return jsonutils.loads(res) if res else {}

    def set_failed_cie_hosts(self, paas_uuid, body):
        rsp = self.do_request_ex(
            "set_failed_cie_hosts", {"paas_uuid": paas_uuid},
            body=jsonutils.dumps(body))
        return jsonutils.loads(rsp) if rsp else {}

    def get_failed_cie_hosts(self, paas_uuid):
        rsp = self.do_request_ex("get_failed_cie_hosts",
                                 {"paas_uuid": paas_uuid})
        return jsonutils.loads(rsp) if rsp else {}

    def set_failed_hosts(self, body):
        rsp = self.do_request_ex(
            "set_failed_hosts", {"paas_uuid": self.paas_uuid},
            body=jsonutils.dumps(body))
        return jsonutils.loads(rsp) if rsp else {}

    def get_failed_hosts(self):
        rsp = self.do_request_ex(
            "get_failed_hosts", {"paas_uuid": self.paas_uuid})
        res = jsonutils.loads(rsp) if rsp else {}
        failed_hosts = res.get('hosts', [])
        for fh in failed_hosts:
            fh['ip'] = ipaddress.ip_address(fh['ip']).compressed
        return res

    def paas_resource_cleanup(self, body):
        rsp = self.do_request_ex(
            'paas_resource_cleanup', {'paas_uuid': self.paas_uuid},
            body=jsonutils.dumps(body))
        return jsonutils.loads(rsp) if rsp else {}

    def paas_resource_cleanup_progress(self):
        rsp = self.do_request_ex(
            'paas_resource_cleanup_progress', {'paas_uuid': self.paas_uuid})
        return jsonutils.loads(rsp) if rsp else {}

    def reconstruction_without_retry(self, body: dict) -> dict:
        rsp = self.do_request_ex(
            'reconstruction', {'paas_uuid': self.paas_uuid},
            body=jsonutils.dumps(body))
        return jsonutils.loads(rsp) if rsp else {}

    def reconstruction(self, body: dict) -> dict:
        start_time = cmn_time.now_stamp()
        interval = 4
        while cmn_time.now_stamp() - start_time < DUPLICATE_RETRY_TIMEOUT:
            try:
                return self.reconstruction_without_retry(body)
            except daisy_exception.Duplicate as e:
                elapsed = cmn_time.now_stamp() - start_time
                LOG.warning(f'reconstruction got duplicate error, '
                            f'retry elapsed: {elapsed:.1f}s, last error: {e}')
                cmn_time.sleep(interval)
                interval = min(interval * 2, 64)
        msg = (f'reconstruction duplicate retry '
               f'timeout after {DUPLICATE_RETRY_TIMEOUT}s')
        LOG.error(msg)
        raise daisy_exception.Duplicate(msg)

    def get_reconstruction_progress(self):
        rsp = self.do_request_ex(
            'get_reconstruction_progress', {'paas_uuid': self.paas_uuid})
        return jsonutils.loads(rsp) if rsp else {}

    def get_paas_template(self, template_name):
        rsp = self.do_request_ex(
            'get_paas_template', {'paas_uuid': self.paas_uuid,
                                  'template_name': template_name})
        return rsp if rsp else {}

    def get_paas_capabilities(self):
        try:
            rsp = self.do_request_ex(
                'get_paas_capabilities', {'paas_uuid': self.paas_uuid})
            return jsonutils.loads(rsp) if rsp else {}
        except daisy_exception.NotFound as e:
            LOG.warning("no found paas capabilities, %s" % e)
            return {}

# Ended by AICoder, pid:tcce9ud589m2d12149860b08a0a63318b5e70a94

    def batch_patch_nodes_id(self, body):
        rsp = self.do_request_ex('batch_patch_nodes_id',
                                 {'paas_uuid': self.paas_uuid}, body=jsonutils.dumps(body))
        return jsonutils.loads(rsp) if rsp else {}

    def set_system_maintenance_mode(self, body: dict) -> dict:
        res = self.do_request_ex('set_system_maintenance_mode',
                                 {"paas_uuid": self.paas_uuid},
                                 body=jsonutils.dumps(body))
        return jsonutils.loads(res) if res else {}

    def get_system_maintenance_mode(self) -> dict:
        res = self.do_request_ex('get_system_maintenance_mode',
                                 {"paas_uuid": self.paas_uuid})
        return jsonutils.loads(res) if res else {}

    def notify_network_modify_complete(self, body: dict):
        res = self.do_request_ex('notify_network_modify_complete',
                                 {'paas_uuid': self.paas_uuid},
                                 body=jsonutils.dumps(body))
        return jsonutils.loads(res) if res else {}

    def etcd_sharding_before_check(self, body: dict) -> dict:
        res = self.do_request_ex('etcd_sharding_before_check',
                                 {'paas_uuid': self.paas_uuid},
                                 body=jsonutils.dumps(body))
        return jsonutils.loads(res) if res else {}

    def get_etcd_sharding_before_check(self) -> dict:
        res = self.do_request_ex('get_etcd_sharding_before_check',
                                 {'paas_uuid': self.paas_uuid})
        return jsonutils.loads(res) if res else {}

    def etcd_sharding_prepare(self, body: dict) -> dict:
        res = self.do_request_ex('etcd_sharding_prepare',
                                 {'paas_uuid': self.paas_uuid},
                                 body=jsonutils.dumps(body))
        return jsonutils.loads(res) if res else {}

    def get_etcd_sharding_prepare(self) -> dict:
        res = self.do_request_ex('get_etcd_sharding_prepare',
                                 {'paas_uuid': self.paas_uuid})
        return jsonutils.loads(res) if res else {}

    def etcd_sharding_do(self, body: dict) -> dict:
        res = self.do_request_ex('etcd_sharding_do',
                                 {'paas_uuid': self.paas_uuid},
                                 body=jsonutils.dumps(body))
        return jsonutils.loads(res) if res else {}

    def get_etcd_sharding_do(self) -> dict:
        res = self.do_request_ex('get_etcd_sharding_do',
                                 {'paas_uuid': self.paas_uuid})
        return jsonutils.loads(res) if res else {}

    def etcd_sharding_rollback(self, body: dict) -> dict:
        res = self.do_request_ex('etcd_sharding_rollback',
                                 {'paas_uuid': self.paas_uuid},
                                 body=jsonutils.dumps(body))
        return jsonutils.loads(res) if res else {}

    def get_etcd_sharding_rollback(self) -> dict:
        res = self.do_request_ex('get_etcd_sharding_rollback',
                                 {'paas_uuid': self.paas_uuid})
        return jsonutils.loads(res) if res else {}

    def get_paas_config(self, param_name: str) -> str:
        res = self.do_request_ex(
            'get_paas_config', {'paas_uuid': self.paas_uuid, 'param_name': param_name})
        body = jsonutils.loads(res) if res else {}
        return body.get('data', {}).get(param_name, '')

    def query_ntp_and_timezone_config(self, paas_uuid=None, config_items=None):
        uuid = paas_uuid or self.paas_uuid
        param = None
        if config_items and len(config_items) == 1:
            config_name_mapping = {
                'time zone': 'timezone',
                'NTP Server': 'ntp'
            }
            if config_items[0] in config_name_mapping:
                param = {'param': config_name_mapping[config_items[0]]}

        res = self.do_request_ex('query_ntp_and_timezone_config',
                                 {'paas_uuid': uuid},
                                 params=param)
        return jsonutils.loads(res) if res else {}

    def update_ntp_and_timezone_config(self, config_items, target_id,
                                        params, paas_uuid=None):
        uuid = paas_uuid or self.paas_uuid
        body = {
            "config_items": config_items,
            "target_id": target_id,
            "tags": ["set"],
            "params": params
        }
        res = self.do_request_ex('update_ntp_and_timezone_config',
                                 {'paas_uuid': uuid},
                                 body=jsonutils.dumps(body))
        result = jsonutils.loads(res) if res else {}
        LOG.info('cosmos update_ntp_and_timezone_config response: %s', result)
        return result

    def proxy_request(self, method: str, url: str, body: Any = None,
                      headers: dict | None = None) -> Any:
        LOG.info('proxy_request: method=%s, url=%s, headers=%s, body=%s',
                 method, url, headers, body)
        return self.do_request_raw(
            method=method,
            url=url,
            body=body,
            headers=headers
        )
