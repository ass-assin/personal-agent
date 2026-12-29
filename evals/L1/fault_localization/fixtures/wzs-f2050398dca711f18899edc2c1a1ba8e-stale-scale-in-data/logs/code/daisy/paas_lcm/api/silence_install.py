# coding: utf-8
import sys
import threading
import io
import six
from threading import Thread
import os
import webob.exc
from oslo_utils import encodeutils
from oslo_log import log as logging
from http import HTTPStatus
from pathlib import Path
from paas_lcm.common.wsgi import Request

from paas_lcm.common import exception
from paas_lcm.common import file_encrypt
from paas_lcm.common import utils
from paas_lcm.common import wsgi
from paas_lcm.common import common
from paas_lcm.common import constant
from paas_lcm.common.paas_excel import (drop_sensitive_global_fields,
                                        encrypt_infra_infos,
                                        encrypt_paas_excel_password)
import daisy.db
from paas_lcm import i18n
import paas_lcm.api.common as api_cmn
# TODO os pxe 安装流程相关，后续去tecs模板后再统一考虑
from daisy.api.v1 import hosts as hosts_v1
from daisy.api.v2 import silence_install
from daisy.api.v2.silence_install import excel_apply as tecs_excel_apply
from daisy.api.v2.silence_install import scan_excel as tecs_scan_excel
from daisy.api.silence_install import common as tecs_silence_cmn
from daisy.api.silence_install import excel_apply as api_excel_apply

from paas_lcm.infra.client.tecsclient import MagnumClient

from paas_lcm.api import networks
from paas_lcm.api.paas_silence_install import scan_excel
from paas_lcm.api.paas_silence_install import excel_apply
from paas_lcm.infra.client import cosmosclient
from paas_lcm.api.backends.openpalette import common as op_cmn
import daisy.db.sqlalchemy.api as db_api
from paas_lcm.app.openpalette_secure import OpenPaletteSecureApp
from paas_lcm.app import utils as paas_utils
from paas_lcm.app.service.task_service import _acquire_flow_lock
from paas_lcm.app.service.scale_out_service import ScaleOutService
from paas_lcm.api.paas_silence_install.paas_deploy_check_step import \
    AfterPaaSDeployCheckStep
from paas_lcm.api.backends import common as paas_cmn
from paas_lcm.api.paas_silence_install import common as paas_silence_cmn
from paas_lcm.api.backends.openpalette import silence_task_common as silence_cmn

LOG = logging.getLogger(__name__)
_ = i18n._
_LW = i18n._LW


def scale_out(req, meta):
    """
    Paas scale out common interface
    Parameters
    ----------
    req: req
    meta: cluster type and data. For example:
        {
            "cluster_id": "xxx",
            "data": {'nodes': [{'net_api_ip': "1.1.1.1"},
                     'labels': 'NIA_product_label:true']
        }
    Returns task_id
    -------
    """
    paas_controller = SilenceInstallController()
    install_meta = dict()
    install_meta["cluster_id"] = meta.get("cluster_id")
    install_meta["paas_excel_data"] = meta.get("data")
    install_meta["cluster_action"] = 'scale_out'
    task_info = paas_controller.install_scan(req, install_meta)
    task_id = task_info['task_id']
    add_task_info = db_api.get_task_info(req.context, task_id)
    if add_task_info.get('silence_status') in ['failed', 'complete']:
        LOG.info("task '%s' is exists, "
                 "Now start set it complete and create a new one." % task_id)

        db_api.task_update(req.context, task_id, {"status": "complete"})
        task_info = paas_controller.install_scan(req, install_meta)
        task_id = task_info['task_id']
    elif add_task_info.get('silence_status') in ['processing']:
        msg = 'task %s, silence is installing, Please check it.'
        LOG.error(msg)
        raise Exception(msg)

    silence_controller = silence_install.SilenceInstallController()
    LOG.info("begin to start scale out OpenPalette")
    silence_controller.install_run(req, task_info)
    return task_id


def update_pxe_discovered_host(req, host_id, host_config, os_status):
    if os_status == 'active':
        LOG.info('popping root_lv_size for OS active PXE host %s'
                 % host_id)
        host_config.pop('root_lv_size', None)
    host_obj = hosts_v1.Controller()
    host_obj.update_host(req, host_id,
                         api_excel_apply.meta_to_headers(host_config))


class SilenceInstallController(object):
    """Manages operations on tasks."""

    def __init__(self, db_api=None):
        self.db_api = db_api or daisy.db.get_api()
        self.net_obj = networks.Controller()

    def scale_out_scan(self, req: Request, meta: dict) -> dict:
        task = db_api.get_task_by_type(req, constant.SCALE_OUT)
        if task:
            return {
                'task_id': task['id'],
                'install_mode': meta.get('install_mode', 'silence_install')
            }
        paas_excel_data = meta.get('paas_excel_data')
        template_reader = None
        if paas_excel_data:
            template_name = 'aio_openpalette.xlsm'
        else:
            template_path: str = meta.get('excel_path', '')
            with open(template_path, 'rb') as f:
                template_reader = io.BytesIO(f.read())
                template_name = Path(template_path).name
        scale_meta = {
            'template_type': 'openpalstte',
            'template_name': template_name}
        if meta.get('scale_type', ''):
            scale_meta['scale_type'] = meta['scale_type']
        task = ScaleOutService().create_task(
            req, scale_meta, template_reader=template_reader,
            paas_excel_data=paas_excel_data,
            is_one_touch_expansion=meta.get('is_one_touch_expansion') is True)
        if not paas_excel_data:
            self.encrypt_excel(meta, '')
        else:
            db_api.update_silence_task_value(task.id, 'json_scale_data', paas_excel_data)
        return {
            'task_id': task.id,
            'install_mode': meta.get('install_mode', 'silence_install')
        }

    @utils.exec_used_time(__file__, sys._getframe().f_lineno)
    def install_scan(self, req: Request, install_meta: dict) -> dict:
        with _acquire_flow_lock():
            LOG.info(f'silence scan meta: {install_meta}')
            cluster_action = install_meta.get('cluster_action', '')
            if cluster_action == 'scale_out':
                return self.scale_out_scan(req, install_meta)
            install_mode = install_meta.get('install_mode', 'silence_install')
            install_scene = install_meta.get('scenes', [])
            cluster_id = install_meta.get('cluster_id')
            tecs_excel_path = install_meta.get('tecs_excel_path')
            paas_excel_data = install_meta.get("paas_excel_data", {})
            is_skip_failed_cie = install_meta.get("is_skip_failed_cie", False)
            is_recover_openpalette = install_meta.get("recover_openpalette", False)
            backuped_dynamic_resource_file = install_meta.get("backuped_dynamic_resource_file", "")  # noqa
            br_file_path = os.path.join(
                constant.UNKNOWN_VERSION_PATH, backuped_dynamic_resource_file)
            if paas_excel_data:
                install_meta['excel_path'] = 'wsgi'
            result = {'install_mode': install_mode}

            task_type = constant.PAAS_SILENCE_INSTALL
            silence_task_check = paas_cmn.check_task_by_type(
                req, task_type, cluster_id)
            silence_task_id = self.get_same_type_task_by_cluster_id(
                silence_task_check, task_type)
            if silence_task_id:
                return {'task_id': silence_task_id, 'msg': 'This task is existed'}
            excel_data = self.prepare_paas_excel_data(
                paas_excel_data, task_type, install_meta)

            install_meta['excel_data'] = excel_data

            infranw_mode = excel_data['global'][0].get('infranw_mode', '') \
                if excel_data.get('global') else ''
            self._recycle_unused_ip(req, cluster_id, cluster_action, infranw_mode)
            # Begin create 'Silence install' task
            task_excel_data = {
                'paas_excel_data': excel_data,
                'cluster_action': cluster_action
            }
            new_task_meta = {
                'type': task_type,
                'name': silence_task_check.get('name'),
                'targets': 'openpalette',
                'hosts': [],
                'cluster_id': cluster_id
            }
            silence_task_meta = {
                'task_meta': new_task_meta,
                'excel_data': task_excel_data,
                'excel_file': install_meta['excel_path'],
                'scenes': install_scene,
                'is_skip_failed_cie': is_skip_failed_cie,
                'is_recover_openpalette': is_recover_openpalette,
                'backuped_dynamic_resource_file': br_file_path}
            self.validate_recover_openpalette(silence_task_meta)
            self.validate_paas_node_uuid(req, excel_data, task_type)
            cur_db_hosts = self.get_current_db_hosts(req)
            self.deal_bm_install(
                cluster_id, cur_db_hosts, excel_data, new_task_meta,
                req, task_excel_data, task_type, tecs_excel_path)
            self.apply_excel(install_meta, req)
            Thread(target=self.encrypt_excel,
                   args=(install_meta, tecs_excel_path,)).start()
            self.create_task_and_set_task_versions(req, result, silence_task_check,
                                                   silence_task_meta, task_type)
            self.init_clean_up_hosts(
                req, task_type, result['task_id'], excel_data, cur_db_hosts)
            return result

    def init_clean_up_hosts(self, req, task_type, task_id, excel_data, cur_db_hosts):
        if task_type != constant.SCALE_OUT:
            return
        scale_out_nodes = paas_silence_cmn.get_template_scale_nodes(
            excel_data['nodes'], cur_db_hosts)
        clean_up_hosts = silence_cmn.build_silence_task_meta(scale_out_nodes)
        LOG.info(f"clean_up_hosts:{clean_up_hosts}")
        silence_cmn.update_step_status_2_silence_task(
            req, task_id, clean_up_hosts,
            silence_cmn.SCALE_OUT_DISCOVER_HOST_STEP, 'complete')

    def get_same_type_task_by_cluster_id(self, silence_task_check, task_type):
        try:

            if silence_task_check.get('action') == 'update':
                silence_task_id = silence_task_check.get('id')
                silence_task_info = silence_task_check.get('task_info')
                if silence_task_info and \
                        silence_task_info.get('silence_status') != 'init':
                    LOG.info('%s task %s is existed.' % (task_type, silence_task_id))
                    return silence_task_id
            return None
        except Exception as e:
            raise wsgi.http_err(HTTPStatus.INTERNAL_SERVER_ERROR,
                                "check task failed", e)

    def prepare_paas_excel_data(
            self, paas_excel_data: dict, task_type: str,
            install_meta: dict) -> dict:
        try:
            excel_data = \
                scan_excel.scan_excel_universal(install_meta['excel_path']) if \
                not paas_excel_data else paas_excel_data
            excel_data = drop_sensitive_global_fields(excel_data)
            excel_data = encrypt_infra_infos(excel_data)
            excel_data = encrypt_paas_excel_password(excel_data)
        except Exception as e:
            raise wsgi.http_err(HTTPStatus.BAD_REQUEST,
                                "scan excel data failed", e)

        if task_type == constant.SCALE_OUT:
            self.add_cluster_action_to_excel_data(excel_data, install_meta)

        return excel_data

    def add_cluster_action_to_excel_data(self, excel_data: dict,
                                         install_meta: dict) -> None:
        if install_meta.get("scale_type") == constant.HORIZONTAL_SCALE_OUT:
            excel_data['cluster_action'] = install_meta['scale_type']

    # Started by AICoder, pid:mf152ceceafc6ac14290086ee1e849007b7463ee
    @staticmethod
    def get_current_db_hosts(req):
        try:
            cur_db_hosts = paas_silence_cmn.get_cur_db_hosts(req)
        except Exception as e:
            LOG.exception(f'get current db hosts failed: {e}')
            raise wsgi.http_err(HTTPStatus.INTERNAL_SERVER_ERROR,
                                "get current db hosts failed")
        return cur_db_hosts

    def deal_bm_install(self, cluster_id, cur_db_hosts, excel_data,
                        new_task_meta, req, task_excel_data, task_type,
                        tecs_excel_path):
        if not paas_silence_cmn.is_bm_install(cur_db_hosts):
            return

        filtered_db_hosts, missing_template_nodes_in_db = \
            paas_silence_cmn.filter_template_nodes_info(
                excel_data['nodes'], cur_db_hosts)
        if len(missing_template_nodes_in_db) > 0:
            msg = f"missing nodes: {missing_template_nodes_in_db}"
            LOG.error(msg)
            raise webob.exc.HTTPBadRequest(explanation=msg)
        if tecs_excel_path:
            if self.check_tecs_excel_needed(req, excel_data):
                try:
                    tecs_excel_meta = self.bm_install(
                        req, cluster_id, tecs_excel_path, excel_data)
                    new_task_meta['hosts'] = tecs_excel_meta['hosts']
                    tecs_meta = {
                        "bm_data": tecs_excel_meta['bm_data'],
                        'hosts': tecs_excel_meta['hosts'],
                        "excel_file": tecs_excel_path
                    }
                    task_excel_data['tecs_meta'] = tecs_meta
                except Exception as e:
                    LOG.exception(f"apply tecs excel data failed: {e}")
                    raise wsgi.http_err(HTTPStatus.BAD_REQUEST,
                                        "apply tecs excel data failed")
        else:
            filtered_db_hosts_id = [host['id'] for host in filtered_db_hosts]
            new_task_meta['hosts'] = filtered_db_hosts_id
            try:
                os_status_init_hosts = \
                    paas_silence_cmn.get_os_status_init_hosts(filtered_db_hosts)

                paas_silence_cmn.set_bm_minion_host_config(
                    req, os_status_init_hosts, excel_data, task_type)
            except Exception as e:
                LOG.exception(f"set bm minion host config failed: {e}")
                raise wsgi.http_err(HTTPStatus.INTERNAL_SERVER_ERROR,
                                    "set bm minion host config failed")

    @staticmethod
    def apply_excel(install_meta: dict, req: Request) -> None:
        try:
            excel_apply_obj = excel_apply.SilenceExcel(req, install_meta)
            excel_apply_obj.excel_apply()
        except Exception as e:
            LOG.exception(f"apply excel data failed: {e}")
            raise wsgi.http_err(HTTPStatus.FORBIDDEN,
                                "apply excel data failed", e)

    def create_task_and_set_task_versions(self, req, result, silence_task_check,
                                          silence_task_meta, task_type):
        try:
            result['task_id'] = tecs_silence_cmn.create_task(
                req, silence_task_check, silence_task_meta)
            self.set_versions_by_task_type(req, result['task_id'], task_type)
            tecs_silence_cmn.complete_silence_task(
                req, silence_task_meta, result['task_id'])
        except Exception as e:
            if result.get("task_id"):
                db_api.task_update(req.context, result['task_id'],
                                   {"status": constant.STATUS_ABORTED})
            raise wsgi.http_err(HTTPStatus.INTERNAL_SERVER_ERROR,
                                "create silence task failed", e)
    # Ended by AICoder, pid:mf152ceceafc6ac14290086ee1e849007b7463ee

    def has_minion_node(self, nodes_data):
        for node in nodes_data:
            node_type = node.get('node_type', '')
            if 'PaaSController' not in node_type:
                return True
        return False

    def validate_recover_openpalette(
            self, silence_task_meta: dict) -> None:
        if not silence_task_meta.get('is_recover_openpalette', False):
            LOG.info("not recover openpalette scenario, skip validate")
            return
        br_file_path = silence_task_meta.get(
            'backuped_dynamic_resource_file', "")
        if not os.path.exists(br_file_path):
            msg = "backuped dynamic resource file %s not found" % br_file_path
            LOG.error(msg)
            raise webob.exc.HTTPBadRequest(explanation=msg)
        nodes_data = silence_task_meta["excel_data"]["paas_excel_data"]['nodes']
        if self.has_minion_node(nodes_data):
            msg = ("template contains minion node is invalid "
                   "in recover openpalette scenario")
            LOG.error(msg)
            raise webob.exc.HTTPBadRequest(explanation=msg)

    def validate_paas_node_uuid(self, req, excel_data, task_type):
        LOG.info("start verifying the node uuids from paas template")
        if task_type != constant.SCALE_OUT:
            LOG.info(f'skip node uuid validate in task type: {task_type}')
            return
        excel_nodes = excel_data.get('nodes', [])
        try:
            illegal_uuids = []
            for node in excel_nodes:
                paas_node_uuid = node.get('uuid', "")
                node_host_name = node.get('hostname', "")
                if paas_node_uuid:
                    paas_nodes = self.db_api.paas_node_get(
                        req.context, {'node_uuid': paas_node_uuid})
                    if paas_nodes and not self._is_old_node_info(
                            req, node_host_name, paas_nodes[0]):
                        illegal_uuids.append({node_host_name: paas_node_uuid})
        except Exception as e:
            msg = "validate paas nodes uuid failed"
            LOG.exception("%s: %s, excel node info: %s", msg, e, excel_nodes)
            raise webob.exc.HTTPServerError(exception=msg)
        if illegal_uuids:
            msg = ("illegal node uuids: %s in excel, these node uuids already "
                   "exist in paas cluster" % illegal_uuids)
            LOG.error(msg)
            raise webob.exc.HTTPBadRequest(explanation=msg)
        LOG.info("verify the node uuids of the paas from excel successfully")

    def _is_old_node_info(self, req, host_name, paas_node):
        host_info = self.db_api.column_hosts_get(
            req.context, 'name', hosts_id=[paas_node['host_id']])
        if host_info and host_info[0].get('name', "") == host_name:
            return True
        return False

    def encrypt_excel(self, install_meta, tecs_excel_path):
        if tecs_excel_path:
            LOG.info(
                "apply tecs excel data success, encrypt excel file %s" %
                tecs_excel_path)
            # 增加加密模板功能，excel表格使用完成后加密保存
            try:
                file_encrypt.FileEncryptOperate(
                    tecs_excel_path, 'encrypt').run()
            except Exception as e:
                msg = "encrypt file failed: %s, please check" % e
                LOG.warning(msg)
        if install_meta.get('excel_path'):
            # encrypt paas excel after scan finished.
            try:
                file_encrypt.FileEncryptOperate(
                    install_meta['excel_path'], 'encrypt').run()
            except Exception as e:
                msg = "encrypt file %s failed: %s, please check" % \
                      (install_meta['excel_path'], e)
                LOG.warning(msg)

    def set_versions_by_task_type(self, req, task_id, task_type):
        if task_type == constant.SCALE_OUT:
            LOG.info('set host versions for scale out')
            self.set_scale_out_versions(req, task_id)
        elif task_type == constant.PAAS_SILENCE_INSTALL:
            LOG.info('revise host version for deploy')
            self.revise_deploy_versions(req, task_id)
        LOG.info("set versions by task type successfully")

    def set_scale_out_versions(self, req, task_id):
        scale_out_targets = ["os", "common_service", "openpalette"]
        try:
            daisy_hosts = api_cmn.get_daisy_hosts(req)
            version_info = self.get_version_by_id(
                req, daisy_hosts, scale_out_targets)
            LOG.info("version info for scale out: {}".format(version_info))
            self.update_version_to_task(req.context, task_id, version_info)
            self.update_host_os_version(req.context, task_id, version_info)
        except Exception as e:
            msg = 'set scale out versions failed'
            raise wsgi.http_err(HTTPStatus.INTERNAL_SERVER_ERROR, msg, e)

    def revise_deploy_versions(self, req, task_id):
        # use for installing patches in deploy
        deploy_targets = ["os", "common_service", "openpalette", "provider"]
        version_info = self.get_deploy_versions(req, deploy_targets)
        LOG.info('versions info for deploy: %s' % version_info)

        self.update_version_to_task(req.context, task_id, version_info)

    def update_host_os_version(self, context, task_id, version_info):
        # TODO only set os host version if bm install
        config_scenarios = db_api.get_task_info(context, task_id). \
            get('targets', {}).get('config_scenarios', [])
        if 'BM_Install' not in config_scenarios:
            LOG.info('not BM_Install scenario, skip set host os version')
            return

        if version_info.get('os'):
            hosts = self.db_api.get_task_hosts(context, task_id)
            for host in hosts:
                version = version_info['os']
                LOG.info('set host version, host: %s, target: %s'
                         % (host['host_id'], 'os'))
                self.db_api.set_host_version(context, host['host_id'],
                                             version['version_id'])

    def update_version_to_task(self, context, task_id, version_info):
        versions = []
        for target, version in version_info.items():
            versions.append(
                {'target': target, 'name': version['version_name'],
                 'patch_ids': version.get('patch_ids', [])})
        self.db_api.update_task_add_info(
            context, task_id, {'versions': versions})

    def get_deploy_versions(self, req, targets):
        versions = {}
        version_list = db_api.version_get_all(req.context)
        for version in version_list:
            version_target = version['target_name']
            if version_target not in targets or version_target in versions:
                continue
            versions[version_target] = {
                'version_name': version['name'],
                'patch_ids': [],
                'version_id': version['id'],
            }

        version_id_to_target = {v['version_id']: target for target, v in
                                versions.items()}
        patches_list = db_api.version_patch_get_all(req.context)
        for patch in patches_list:
            version_id = patch['version_id']
            if version_id in version_id_to_target:
                target = version_id_to_target[version_id]
                versions[target]['patch_ids'].append(patch['id'])
        return versions

    @staticmethod
    def get_version_by_id(req, hosts, scale_out_target):
        versions = {}
        if len(hosts) <= 0:
            LOG.error('hosts is empty')
            return versions

        host = hosts[0]
        host_version_list = common.get_host_versions(
            req.context, host['id'], order_by='HostVersions.updated_at.asc()')
        for host_version in host_version_list:
            target = host_version['target']
            if target not in scale_out_target:
                continue
            if target in versions and host_version['patch_id'] not in \
                    versions[target]['patch_ids']:
                versions[target]['patch_ids'].append(host_version['patch_id'])
                continue
            versions[target] = {
                'version_name': host_version['version_name'],
                'patch_ids': [host_version['patch_id']],
                'version_id': host_version['version_id'],
            }

        return versions

    def check_tecs_excel_needed(self, req, excel_data):
        deploy_mode = api_cmn.get_deploy_mode(req.context)
        tcf_scenario_id = deploy_mode.get('tcf_scenario_id', '')
        if tcf_scenario_id in ['2', '3']:
            LOG.info('UME needs tecs excel to configure daisyha')
            return True
        excel_nodes = excel_data.get('nodes', [])
        for node in excel_nodes:
            if node.get('type') == 'BM' and not node.get('uuid'):
                LOG.info('BM host without uuid exists, needing tecs excel')
                return True
        return False

    def bm_install(self, req, cluster_id, tecs_excel_path, paas_excel_data):
        try:
            host_obj = hosts_v1.Controller()
            host_list = host_obj.detail(req).get('nodes', [])
            excel_data = tecs_scan_excel.scan_excel(
                tecs_excel_path, host_list=host_list)
        except exception.Forbidden as e:
            msg = ("scan excel data failed: %s" % utils.exception_to_str(e))
            LOG.error(msg)
            raise webob.exc.HTTPForbidden(explanation=msg)
        bm_data = {}
        install_meta = {
            'excel_data': excel_data,
            'host_list': host_list,
            'dvs_config': [],
            'cluster_id': cluster_id
        }
        paas_install_meta = {
            "excel_data": paas_excel_data,
            "host_list": host_list
        }
        try:
            excel_apply_obj = tecs_excel_apply.SilenceExcel(req, install_meta)

            excel_apply_obj.scenario = \
                excel_apply_obj.check_task_scene(
                    excel_apply_obj.excel_data,
                    excel_apply_obj.host_list)
            excel_apply_obj.excel_data["hosts"] = \
                excel_apply_obj.check_host_status(
                    excel_apply_obj.excel_data["hosts"],
                    excel_apply_obj.host_list)
            excel_apply_obj.check_instance_hosts(
                excel_apply_obj.excel_data["hosts"],
                [h['name'] for h in excel_apply_obj.host_list])

            self.update_os_version_id(req, excel_apply_obj)
            excel_apply_obj.set_host_config(update_pxe_discovered_host)

            partition_apply_obj = excel_apply.PartitionApply(req, paas_install_meta)
            hosts_id = [host['id'] for host in
                        excel_apply_obj.excel_data["hosts"]]
            partition_apply_obj.apply_partition_info(hosts_id)
        except Exception as e:
            msg = ("apply excel data failed: %s" % utils.exception_to_str(e))
            LOG.error(msg)
            raise webob.exc.HTTPForbidden(explanation=msg)
        result = {"bm_data": bm_data, "hosts": hosts_id}
        return result

    def get_version_id_by_name(self, version_name, version_list):
        for version_meta in version_list:
            if version_meta['name'] == version_name \
                    or version_meta['version'] == version_name:
                return version_meta['id']
        msg = "%s not exist in daisy" % version_name
        LOG.error(msg)
        raise Exception(msg)

    def update_os_version_id(self, req, excel_apply_obj):
        ver_filters = {'target_name': 'os'}
        os_version_list = self.db_api.version_get_all(
            req.context, ver_filters)
        os_version_list = sorted(os_version_list,
                                 key=lambda item: item["created_at"],
                                 reverse=True)
        default_os_version_id = \
            os_version_list[0]['id'] if len(os_version_list) > 0 else ""
        for host in excel_apply_obj.excel_data["hosts"]:
            if host["os_version_file"]:
                host_os_version_id = \
                    self.get_version_id_by_name(host["os_version_file"],
                                                os_version_list)
                host["os_version_id"] = host_os_version_id
            else:
                host["os_version_id"] = default_os_version_id

    def _get_magnum_used_ips_set(self, req, cluster_id):
        cluster_config = self.db_api.get_cluster_config(
            req.context, cluster_id)
        magnum_cluster_id = cluster_config.get(
            'magnum_cluster', {}).get('id')
        if not magnum_cluster_id:
            msg = 'no magnum cluster, can not scale out'
            LOG.error(msg)
            raise webob.exc.HTTPForbidden(explanation=msg)
        paas_account = cluster_config.get('paas_account', {})
        paas_project = paas_account.get(
            'project_name') or op_cmn.DEFAULT_PROJ_NAME
        cluster_info = MagnumClient(paas_project).get_cluster_info(
            magnum_cluster_id) or {}
        node_list = (cluster_info.get('master_node_infos', [])
                     + cluster_info.get('node_infos', []))
        used_ips = []
        for node in node_list:
            node_nets = node.get('node_nets', {})
            for item in list(node_nets.values()):
                if not item:
                    continue
                if isinstance(item, six.string_types):
                    used_ips.append(item)
                elif isinstance(item, list):
                    used_ips.extend(item)
        magnum_used_ips_set = set(filter(None, used_ips))
        LOG.info('current cluster used ip list: %s' % used_ips)
        if not used_ips:
            msg = 'no used ips founded from magnum'
            LOG.error(msg)
            raise webob.exc.HTTPForbidden(explanation=msg)
        return magnum_used_ips_set

    def _get_assigned_ips_set(self, req, cluster_id):
        LOG.info('Start to get assigned ips set for %s cluster networks'
                 % cluster_id)
        assigned_ips_set = set()
        cluster_networks = self.db_api.column_networks_get(
            req.context, ['id'], filters={'cluster_id': cluster_id})
        for network in cluster_networks:
            assigned_nets = self.db_api. \
                get_assigned_networks_by_network_id(req.context,
                                                    network['id'])
            for assigned_net in assigned_nets:
                assigned_ips_set.add(assigned_net.ip)
        return assigned_ips_set

    def get_used_ips_set(self, req, cluster_id, infranw_mode):
        assigned_ips_set = self._get_assigned_ips_set(req, cluster_id)
        if (not paas_cmn.check_magnum_active(req)
                or infranw_mode == 'overlay'):
            LOG.info('Start to get used ips from assigned networks'
                     ' when magnum not exist or infanw_mode is overlay.')
            return assigned_ips_set
        magnum_used_ips_set = self._get_magnum_used_ips_set(req, cluster_id)
        return assigned_ips_set | magnum_used_ips_set

    def _recycle_unused_ip(self, req, cluster_id, cluster_action,
                           infranw_mode=None):
        if cluster_action != 'scale_out':
            self.db_api.delete_networks_info_by_cluster_id(
                req.context, cluster_id)
        else:
            used_ips_set = self.get_used_ips_set(req, cluster_id,
                                                 infranw_mode)
            assigned_ips_set = self.net_obj.get_paas_used_ips(req, cluster_id)
            LOG.info('daisy assigned ip list: %s' % assigned_ips_set)
            if not assigned_ips_set:
                msg = 'no ips assigned by daisy'
                LOG.error(msg)
                raise webob.exc.HTTPForbidden(explanation=msg)

            unused_ips = list(assigned_ips_set - used_ips_set)
            LOG.info('current cluster not used ip list: %s' % unused_ips)
            if unused_ips:
                LOG.info('recycle unused ip list: %s' % unused_ips)
                self.net_obj.recycle_not_used_ips_for_paas(
                    req, cluster_id, ips_list=unused_ips)
                LOG.info('recycle unused ip successfully')
            else:
                LOG.info('no need to recycle unused ip')

    def start_check(self, req, meta):
        """
        :param req:
        :param meta: {
                    "cluster_id": "abcd-dcab-eeff-1122",
                    "auto_retry": true,
                    "is_skip_failed_cie": false,
                    "ignored_cie_hosts": ["node_xx", "node_yy"]
        }
        :return:
        """
        deploy_check = self.get_deploy_check_class(db_api, req, meta)
        t = threading.Thread(target=deploy_check.run)
        t.start()
        return {"timeout": 3600}

    def get_deployed_paas_status(self, req, meta):
        """
        :param req:
        :param meta: {'cluster_id': '***'}
        :return:
        """
        deploy_check = self.get_deploy_check_class(db_api, req, meta)
        return deploy_check.progress()

    def get_deploy_check_class(self, db_api, req, meta):
        paas_silence_install_task = paas_utils.get_paas_silence_install_task(
            db_api, req
        )
        if not paas_silence_install_task:
            raise webob.exc.HTTPBadRequest(msg='no task found')
        task_id = paas_silence_install_task.get('id')
        cluster_id = meta.get('cluster_id')
        auto_retry = meta.get('auto_retry', False)
        return AfterPaaSDeployCheckStep(req, cluster_id, task_id, auto_retry)

    def get_paas_version(self, req, meta):
        """
        :param req:
        :param meta:{'cluster_id': '***'}
        :return: {'version': 'v7.21.40.06'}
        """
        try:
            cosmos_host = op_cmn.get_cosmos_host(req)
            cosmos_client = cosmosclient.CosmosClient(cosmos_host['ip'])
            cluster_id = meta.get('cluster_id')
            cluster_config = db_api.get_cluster_config(req.context,
                                                       cluster_id)
            paas_uuid = cluster_config.get('paas_cluster', {}).get('id')
            if not paas_uuid:
                msg = 'no paas uuid found in daisy, please complete paas ' \
                      'deployment first'
                raise webob.exc.HTTPBadRequest(explanation=msg)
            url = '/api/v1/paas/{}/version'.format(paas_uuid)
            LOG.info('Get paas version')
            result = cosmos_client.get_version_after_install(paas_uuid)
            if not result:
                msg = 'Get version failed:{}'.format(url)
                LOG.error(msg)
                raise webob.exc.HTTPBadRequest(explanation=msg)
            else:
                msg = 'Get version success:%s' % result
                LOG.info(msg)
                return result
        except Exception as e:
            msg = utils.exception_to_str(e)
            LOG.exception(msg)
            raise webob.exc.HTTPBadRequest(explanation=msg)

    def openpalette_post_task(self, req, meta):
        trigger_phase = meta.get('trigger_phase', '')
        is_skipped = meta.get("is_skip_failed_cie", False)
        skipped_hosts = meta.get("ignored_cie_hosts", [])
        skipped_ids = []
        if is_skipped:
            for name in skipped_hosts:
                host_id = db_api.get_host_id_by_name(req.context, name)
                if host_id:
                    skipped_ids.append(host_id)
        LOG.info(f"skipped_ids:{skipped_ids}, skipped_host:{skipped_hosts},"
                 f"is_skipped:{is_skipped}")
        if not trigger_phase:
            msg = "no param triger_phase"
            LOG.error(msg)
            raise webob.exc.HTTPBadRequest(explanation=msg)

        t = threading.Thread(target=self.exec_openpalette_secure,
                             args=(req, trigger_phase, skipped_ids))
        t.start()
        return {"message": "ok"}

    def exec_openpalette_secure(self, req, trigger_phase, skipped_ids=None):
        try:
            hosts_ip = api_cmn.get_hosts_mgnt_ip_by_hosts_id(
                req, skipped_ids=skipped_ids)
            LOG.info(f"need exec_openpalette_secure hosts_ip: {hosts_ip}")
            openpalette_secure_app = \
                OpenPaletteSecureApp(req, trigger_phase, hosts_ip)
            openpalette_secure_app.exec_openpalette_secure()
        except Exception as e:
            LOG.exception('auto anhance error %s' % utils.exception_to_str(e))


class RequestDeserializer(wsgi.JSONRequestDeserializer):
    def _deserialize(self, request):
        result = {}
        result["meta"] = utils.get_dict_meta(request)
        return result

    def install_scan(self, request):
        result = {}
        result["install_meta"] = utils.get_dict_meta(request)
        return result

    start_check = _deserialize
    get_deployed_paas_status = _deserialize
    get_paas_version = _deserialize
    openpalette_post_task = _deserialize


class ResponseSerializer(wsgi.JSONResponseSerializer):

    def install_scan(self, response, result):
        response.status = 201
        response.headers['Content-Type'] = 'application/json'
        body = self.to_json(dict(status=result))
        response.body = encodeutils.to_utf8(body)
        return response

    def response(self, response, result):
        response.status = 201
        response.headers['Content-Type'] = 'application/json'
        body = self.to_json(result)
        response.body = encodeutils.to_utf8(body)
        return response

    start_check = response
    get_deployed_paas_status = response
    get_paas_version = response
    openpalette_post_task = response


def create_resource():
    """Task resource factory method"""
    deserializer = RequestDeserializer()
    serializer = ResponseSerializer()
    controller = SilenceInstallController()
    return wsgi.Resource(controller, deserializer, serializer)
