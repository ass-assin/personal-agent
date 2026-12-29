# Copyright 2010-2011 OpenStack Foundation
# All Rights Reserved.
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

"""
Reference implementation registry server WSGI controller
"""
import json
import time
import re
import ipaddress
from typing import Any
from oslo_log import log as logging
from oslo_utils import encodeutils
from webob import exc

import calla.db
from calla import i18n
from calla.common import wsgi, utils
from calla.api.v1 import ceph_device
from calla.api.v1 import storage_backend
from calla.api.v1.tasks import Task, in_task
from calla.common.tecsclient import CephClient, PaaSClient
from calla.common import system_mode
from calla.common.cephcsi_plcm.cephcsi_dynamic_config import PlcmConfController
from calla.api import common

LOG = logging.getLogger(__name__)
_ = i18n._
_LE = i18n._LE
_LI = i18n._LI
_LW = i18n._LW


def check_name_rule(name, maxlength=253):
    if not re.match(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])"
                    r"?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$", name):
        msg = 'invalid name %s: ' \
              'it can only contains lowercase letters, numbers, dashes ' \
              'and dot, and must start with a lowercase letter or numbers,' \
              'and must end with a lowercase letter or numbers' % name
        LOG.error(msg)
        raise exc.HTTPBadRequest(explanation=msg)
    if len(name) > maxlength:
        msg = 'invalid name %s: ' \
              'the length cannot exceed %s' % (name, maxlength)
        LOG.error(msg)
        raise exc.HTTPBadRequest(explanation=msg)


def check_fs_param(fs_param, maxlength):
    if not re.match(r'^[a-zA-Z0-9_][a-zA-Z0-9._-]*$', fs_param):
        msg = 'invalid fs_param %s: ' \
              'it must start with a letter, number, or underscore, ' \
              'and can only contain letters, numbers, dots, underscores, and hyphens.' \
              % fs_param
        LOG.error(msg)
        raise exc.HTTPBadRequest(explanation=msg)
    if len(fs_param) > maxlength:
        msg = 'invalid fs_param %s: ' \
              'the length must be between 1 and %s characters.' % (fs_param, maxlength)
        LOG.error(msg)
        raise exc.HTTPBadRequest(explanation=msg)


def check_storage_device_and_cephx_user(param, maxlength):
    pattern = r'^[a-zA-Z0-9][a-zA-Z0-9-_]*[a-zA-Z0-9]$'
    if not re.match(pattern, param):
        msg = "invalid param %s: It must start or end with a number or letter, " \
              "and can only contain uppercase and lowercase letters, numbers, " \
              "underscores, and underlines" % param
        LOG.error(msg)
        raise exc.HTTPBadRequest(explanation=msg)
    if len(param) > maxlength:
        msg = 'invalid param %s: ' \
              'the length must be between 2 and %s characters.' % (param, maxlength)
        LOG.error(msg)
        raise exc.HTTPBadRequest(explanation=msg)


class Controller(storage_backend.Controller):
    def __init__(self):
        super(Controller, self).__init__('Paas', 'PaaSBackend')
        self.db_api = calla.db.get_api()
        self.models = calla.db.models

    def get_paas_backends(self, req):
        try:
            paas_backends = \
                self.db_api.TableOperator(self.models.PaaSBackend).list(
                    req.context)
            cephfs_devices = \
                self.db_api.TableOperator(self.models.CephfsDevice).list(
                    req.context)
            cephfs_id_name_dict = {}
            for cephfs_device in cephfs_devices:
                cephfs_id_name_dict[cephfs_device['id']] = \
                    cephfs_device['device_name']
            for paas_backend in paas_backends:
                if paas_backend.get('storage_device'):
                    storage_device_name = cephfs_id_name_dict.get(
                        paas_backend['storage_device'], '')
                    paas_backend['storage_device'] = storage_device_name
        except Exception as e:
            msg = "Get PaaS Backend failed"
            LOG.exception("%s: %s" % (msg, e))
            raise exc.HTTPForbidden(explanation=msg)
        LOG.info("Get PaaS Backend successfully: %s" % paas_backends)
        return dict(paas_backends=paas_backends)

    def get_paas_backend_device(self, req):
        try:
            storage_devices = []
            cephfs_devices = \
                self.db_api.TableOperator(self.models.CephfsDevice).list(
                    req.context)
            for cephfs_device in cephfs_devices:
                storage_device = {'name': cephfs_device.get('device_name'),
                                  'id': cephfs_device.get('id')}
                users_string = cephfs_device.get('cephx_user')
                users_string = (
                    users_string + ',' +
                    cephfs_device['distribute_failed_user'] if
                    cephfs_device.get('distribute_failed_user') else
                    users_string)
                users = users_string.split(',') if users_string else []
                storage_device['users'] = users
                storage_devices.append(storage_device)
        except Exception as e:
            msg = "Get PaaS Backend device failed"
            LOG.error("%s: %s", msg, e)
            raise exc.HTTPForbidden(explanation=msg)
        LOG.info("Get PaaS Backend device successfully: %s" %
                 storage_devices)
        return dict(devices=storage_devices)

    def get_selected_storage_device(self, paas_backend, cephfs_devices):
        storage_device = paas_backend.get('storage_device')
        selected_cephfs_device = \
            [cephfs_device for cephfs_device in cephfs_devices if
             cephfs_device.get('device_name') == storage_device]
        if not selected_cephfs_device:
            msg = 'Can not find storage device named %s in ' \
                  'db' % storage_device
            LOG.error(msg)
            raise exc.HTTPBadRequest(msg)
        return selected_cephfs_device[0].get('id')

    def get_db_backend_info(self, paas_backend, device_backend_dict):
        device_id_db = paas_backend.get('storage_device')
        paas_backend_meta = {
            'name': paas_backend.get('name'),
            'cephx_user': paas_backend.get('cephx_user'),
            'fs_name': paas_backend.get('fs_name'),
            'fs_pool': paas_backend.get('fs_pool'),
            'storage_device': device_id_db}
        sto_cls_name = paas_backend.get("storageclass_name")
        if sto_cls_name:
            paas_backend_meta["storageclass_name"] = sto_cls_name
        if device_id_db not in device_backend_dict:
            device_backend_dict[device_id_db] = [paas_backend_meta]
        else:
            device_backend_dict[device_id_db].append(paas_backend_meta)
        return device_backend_dict

    def get_add_backend_meta_and_device_info(self, req, meta):
        """
        param: meta={'backend_meta': [{'name': 'paas1', 'fs_name': 'fa_name',
        'stoarge_device': 'cephfs_device', 'fs_pool': 'fs_pool',
        'cephx_user': 'app_user'}]
        return: analysis_meta_info = {'ceph_info': {cephfs_id: {cephfs_info}},
        'backend_add_info': [{paas_backend_info}]:,
        'backend_generate_info': {cephfs_id: [paas_backend_info]}}
        """
        LOG.info('Begin to get storage_device and backend info when add')
        ceph_id_info_dict = {}
        device_backend_dict = {}
        paas_backends_add_list = []
        cephfs_devices = self.cephfs_devices_tb.list(req.context)
        for cephfs_device in cephfs_devices:
            ceph_id_info_dict[cephfs_device.get('id')] = cephfs_device
        paas_backends = meta.get('backend_meta')
        for paas_backend in paas_backends:
            selected_device_id = self.get_selected_storage_device(
                paas_backend, cephfs_devices)
            paas_backend['storage_device'] = selected_device_id
            paas_backends_add_list.append(paas_backend)
            if selected_device_id not in device_backend_dict:
                device_backend_dict[selected_device_id] = [paas_backend]
            else:
                device_backend_dict[selected_device_id].append(paas_backend)
        paas_backends_in_db = self.backends_tb.list(req.context)
        for paas_backend in paas_backends_in_db:
            device_backend_dict = self.get_db_backend_info(
                paas_backend, device_backend_dict)
        analysis_meta_info = {'ceph_info': ceph_id_info_dict,
                              'backend_add_info': paas_backends_add_list,
                              'backend_generate_info': device_backend_dict}
        return analysis_meta_info

    def config_paas_backend(self, req, backend_conf):
        LOG.info('Begin to config PaaS Backends')
        try:
            paas_client = PaaSClient()
            return_status = paas_client.paas_config(backend_conf)
        except Exception as e:
            err_msg = "Config PaaS Backends failed: %s" % e
            LOG.error(err_msg)
            raise exc.HTTPForbidden(err_msg)
        if return_status == 204:
            LOG.info('Config PaaS Backends successfully')
        else:
            err_msg = "Config PaaS Backends failed, return_code: " \
                      "%s." % return_status
            LOG.error(err_msg)
            raise exc.HTTPForbidden(err_msg)

    def push_ceph_config(self, req, ceph_id, user, pools):
        try:
            global_request_id = req.environ.get(
                'HTTP_X_OPENSTACK_REQUEST_ID', '')
            cephfs_device_info = \
                self.cephfs_devices_tb.get(req.context, ceph_id)
            token_info = self.login_ceph_device(req, cephfs_device_info)
            if token_info.get('access_version') == 'v2':
                msg = "The Ceph version does not match."
                LOG.error(msg)
                raise exc.HTTPForbidden(msg)
            fsid = cephfs_device_info.get('cluster_id')
            device_name = cephfs_device_info.get('device_name')
            client_obj = CephClient(
                host=cephfs_device_info.get('management_ip'),
                port=int(cephfs_device_info.get('port')),
                token_id=token_info.get('token'),
                session_id=token_info.get('session'),
                access_version=token_info.get('access_version'),
                global_request_id=global_request_id)
            result = client_obj.set_storage_pools_access_user(
                fsid, device_name, user, pools)
            request_id = result.get("request_id", "")
            ceph_device.Controller()._wait_for_task_stable(
                client_obj, request_id)
        except Exception as e:
            msg = 'set storage pools access user failed: %s' % e
            LOG.error(msg)
            raise exc.HTTPForbidden(msg)

    def is_scenario_two(self, req):
        paas_cinder_bkd_scenario = ['2']
        tcf_scenario = common.get_deploy_mode(req)
        scenario_id = tcf_scenario.get('tcf_scenario_id', '')
        return scenario_id in paas_cinder_bkd_scenario

    def process_paas_backend(self, req, backend_conf):
        if self.is_scenario_two(req):
            plcm_client = PlcmConfController()
            plcm_client.dynamic_config_modify(backend_conf)
        else:
            self.config_paas_backend(req, backend_conf)

    def add_paas_backend_thread_bin(self, req, meta, task_id):
        progress = '20'
        try:
            task = Task()
            task.id = task_id
            meta_info = self.get_add_backend_meta_and_device_info(req, meta)
            paas_backends_add = meta_info.get('backend_add_info', [])
            for paas_backend_data in paas_backends_add:
                self.push_ceph_config(
                    req, paas_backend_data.get('storage_device', ''),
                    paas_backend_data.get('cephx_user', ''),
                    paas_backend_data.get('fs_pool', ''))
            backend_conf = self.generate_paas_backend_config(
                req, meta_info.get('backend_generate_info'),
                meta_info.get('ceph_info'), 'add')
            task.status = 'processing'
            progress = '60'
            task.update_and_publish_task(req, progress=progress)
            self.process_paas_backend(req, backend_conf)
            for paas_backend_data in paas_backends_add:
                paas_backend_data['status'] = 'success'
                self.backends_tb.add(req.context, paas_backend_data)
            task.status = 'success'
            LOG.info("Add PaaS Backend successfully")
            task.update_and_publish_task(req, progress='100')
        except Exception as e:
            msg = "Add PaaS Backend failed"
            LOG.error("%s: %s" % (msg, e))
            task.messages = msg
            task.status = 'failed'
            task.update_and_publish_task(req, progress=progress)

    def _check_add_params(self, meta):
        paas_backend_meta = ['name', 'storage_device', 'fs_name',
                             'fs_pool', 'cephx_user']
        for backend_meta in meta.get('backend_meta', []):
            self._check_params(paas_backend_meta, backend_meta)
            check_name_rule(backend_meta.get("name"), 63)
            check_fs_param(backend_meta.get("fs_name"), 255)
            check_fs_param(backend_meta.get("fs_pool"), 255)
            check_storage_device_and_cephx_user(backend_meta.get("storage_device"), 125)
            check_storage_device_and_cephx_user(backend_meta.get("cephx_user"), 125)
            if backend_meta.get("storageclass_name"):
                check_name_rule(backend_meta.get("storageclass_name"), 253)

    def _create_add_task_execute(self, req: Any, meta: dict,
                                 backends: list) -> dict:
        backend_meta: Any = meta.get('backend_meta')
        backends_name = [backend.get('name') for backend in backend_meta]
        if backends_name:
            desc_i18n = utils.generate_i18n_desc(lambda lang: "%s: %s" % (
                utils.trans_i18n(lang, "Backend Name"),
                ','.join(backends_name)))
        else:
            desc_i18n = utils.get_i18n_desc('No paas backend need config')
        task = self._create_task_new(req, meta, desc_i18n)
        task.name = 'Add PaaS Backend'
        task.name_i18n = utils.get_i18n_message(req, task.name)
        task.remote_ip = req.environ.get('HTTP_CLIENT_ADDR', 'N/A')
        task.operate_user = req.environ.get('HTTP_OPERATE_USER', '')
        task.add_and_publish_task(req)

        self._dispatch_greenthread(
            self.add_paas_backend_thread_bin, req, meta, task.id)
        return dict(result=True, task_id=task.id, task_target_id=task.target_id)

    def _check_backend_status(self, backends, operation):
        for backend in backends:
            if backend.get('status') == 'processing':
                msg = (_("%s backend %s is processing and can not do %s at "
                         "the same time, please wait")
                       % (self.backend_name, backend.get('name'), operation))
                raise exc.HTTPBadRequest(msg)
        task_name_list = ['Add PaaS Backend', 'Delete Paas Backend']
        processing_tasks = calla.db.get_api().get_processing_tasks_with_name(
            task_name_list)
        if processing_tasks:
            processing_task_names = \
                [task.get('name') for task in processing_tasks]
            msg = 'PaaS Backend related tasks %s are processing, ' \
                  'can not execute ' % \
                  processing_task_names
            raise exc.HTTPBadRequest(msg)

    def add_paas_backend(self, req, meta):
        return self.add_backend(req, meta)

    def get_update_backend_meta_and_device_info(self, req, cephfs_devices):
        """
        return: analysis_db_info={'ceph_info': {cephfs_id: cephfs_info},
        'backend_generate_info': {cephfs_id: [{paas_backend_info}]}}
        """
        LOG.info('Begin to get storage_device and backend info when update')
        ceph_id_info_dict = {}
        device_backend_dict = {}
        for cephfs_device in cephfs_devices:
            ceph_id_info_dict[cephfs_device.get('id')] = cephfs_device
        paas_backends_in_db = self.backends_tb.list(req.context)
        for paas_backend in paas_backends_in_db:
            device_backend_dict = self.get_db_backend_info(
                paas_backend, device_backend_dict)
        analysis_db_info = {'ceph_info': ceph_id_info_dict,
                            'backend_generate_info': device_backend_dict}
        return analysis_db_info

    # def _check_update_params(self, meta):
    #     required_params = ['backend_meta', 'backend_id']
    #     self._check_params(required_params, meta)

    # @in_task("Update Manila Backend")
    # def _create_update_task_execuate(self, req, meta):
    #     backend_meta = meta.get('backend_meta')
    #     descs = [utils.get_i18n_message(req, 'name'), ": ",
    #              meta.get('backend_meta').get('name')]
    #     task = self._create_task(req, backend_meta, descs)
    #     ori_backend_meta = self.backends_tb.get(req.context,
    #                                             meta.get('backend_id'))
    #     backend_index = ori_backend_meta.get('backend_index')
    #     self._dispatch_greenthread(self._operate_backend,
    #                                req, 'update', backend_meta, task.id,
    #                                backend_index, meta.get('backend_id'))
    #     return task

    def update_paas_backend(self, req, meta):
        pass

    def get_delete_backend_meta_and_device_info(self, req, backend_ids):
        """
        return: analysis_db_info={'ceph_info': {cephfs_id: cephfs_info},
        'backend_generate_info': {cephfs_id: [{paas_backend_info}]}}
        """
        LOG.info('Begin to get storage_device and backend info '
                 'when delete')
        ceph_id_info_dict = {}
        device_backend_dict = {}
        cephfs_devices = self.cephfs_devices_tb.list(req.context)
        for cephfs_device in cephfs_devices:
            ceph_id_info_dict[cephfs_device.get('id')] = cephfs_device
        paas_backends_in_db = self.backends_tb.list(req.context)
        for paas_backend in paas_backends_in_db:
            if paas_backend.get('id') in backend_ids:
                continue
            device_backend_dict = self.get_db_backend_info(
                paas_backend, device_backend_dict)
        analysis_db_info = {'ceph_info': ceph_id_info_dict,
                            'backend_generate_info': device_backend_dict}
        return analysis_db_info

    def delete_paas_backends_bin(self, req, paas_backends, task_id):
        progress = '20'
        try:
            task = Task()
            task.id = task_id
            delete_info = self.get_delete_backend_meta_and_device_info(
                req, paas_backends)
            backend_conf = self.generate_paas_backend_config(
                req, delete_info.get('backend_generate_info'),
                delete_info.get('ceph_info'), 'delete')
            task.status = 'processing'
            progress = '60'
            task.update_and_publish_task(req, progress=progress)
            self.process_paas_backend(req, backend_conf)
            for paas_backend_id in paas_backends:
                self.backends_tb.destroy(req.context, paas_backend_id)
            task.status = "success"
            task.update_and_publish_task(req, progress='100')
        except Exception as e:
            msg = "Delete PaaS Backend failed"
            LOG.error("%s: %s", msg, e)
            task.messages = msg
            task.status = 'failed'
            task.update_and_publish_task(req, progress=progress)

    def _check_delete_params(self, req):
        required_params = ['id']
        for param in required_params:
            if not req.params.get(param, ''):
                msg = "Request does not have %s!" % param
                LOG.error(msg)
                raise exc.HTTPBadRequest(msg)

    @in_task("Delete Paas Backend")
    def _create_delete_task_execute(self, req, backends):
        paas_backends_id_list = req.params.get('id', '').split(",")
        backend_map = {backend.get('id'): backend for backend in backends}
        delete_backend_names = []
        for paas_backend_id in paas_backends_id_list:
            if paas_backend_id in backend_map:
                delete_backend_names.append(backend_map[paas_backend_id].get(
                    'name'))
            else:
                msg = "No Paas Backend with id %s in db" % paas_backend_id
                LOG.error(msg)
                raise exc.HTTPBadRequest(msg)
        if not self.is_scenario_two(req):
            self.whether_paas_bkd_can_be_deleted(delete_backend_names)
        LOG.info("paas backends: %s to be deleted" % delete_backend_names)
        meta = {'target_id': req.params.get('target_id')}
        desc_i18n = utils.generate_i18n_desc(lambda lang: "%s: %s" % (
            utils.trans_i18n(lang, "Backend Name"),
            ','.join(delete_backend_names)))
        task = self._create_task_new(req, meta, desc_i18n)
        self._dispatch_greenthread(self.delete_paas_backends_bin,
                                   req, paas_backends_id_list, task.id)
        return task

    def delete_paas_backends(self, req):
        self.delete_backends(req)

    def login_ceph_device(self, req, ceph_info):
        login_password = utils.aes_decrypt(ceph_info['password'])
        try:
            global_request_id = req.environ.get(
                'HTTP_X_OPENSTACK_REQUEST_ID', '')
            login_info = CephClient(
                ceph_info['management_ip'], int(ceph_info['port']),
                global_request_id=global_request_id).login(
                ceph_info['username'], login_password)
            token = login_info['token']
            session = login_info['session']
            access_v = CephClient(
                host=ceph_info['management_ip'], port=int(ceph_info['port']),
                token_id=token, session_id=session,
                global_request_id=global_request_id).get_access_version()
            token_info = {'token': token, 'session': session,
                          'access_version': access_v}
            return token_info
        except Exception as e:
            msg = "Login ceph manage node failed. %s" % e
            LOG.error(msg)
            raise exc.HTTPForbidden(msg)

    def get_ceph_config(self, ceph_client_obj, ceph_info):
        try:
            mon_hosts = ''
            ceph_config_info = ceph_client_obj.get_ceph_conf_content(
                ceph_info.get('cluster_id'))
            ceph_configs = ceph_config_info.get('content', '').split('\n')
            for ceph_config in ceph_configs:
                if 'mon_host' not in ceph_config:
                    continue
                mon_hosts = ceph_config.split('= ')[1]
            return mon_hosts
        except Exception as e:
            msg = "Get ceph config failed. %s" % e
            LOG.error(msg)
            raise exc.HTTPForbidden(msg)

    def get_ceph_key_for_users(self, ceph_client_obj, ceph_info):
        try:
            user_kerying_dict = {}
            key_info_content = ceph_client_obj.get_ceph_keys_content(
                ceph_info.get('cluster_id'), ceph_info.get('device_name'))
            for key_info in key_info_content:
                user_kerying_dict[key_info.get('name')] = key_info.get('key')
            return user_kerying_dict
        except Exception as e:
            msg = "Get ceph kerying failed. %s" % e
            LOG.error(msg)
            raise exc.HTTPForbidden(msg)

    def generate_paas_backend_config(
            self, req, paas_backend_data, cephfs_device_dict, operation):
        """
        param: paas_backend_data = {cephfs_id: [{paas_backend_info}]}
               cephfs_device_dict = {cephfs_id: cephfs_info}
        """
        LOG.info('Begin to generate json to config PaaS Backend')
        paas_enable_list = []
        paas_sci_driver_list = []
        try:
            global_request_id = req.environ.get(
                'HTTP_X_OPENSTACK_REQUEST_ID', '')
            for cephfs_device_id in paas_backend_data:
                cephfs_device_info = cephfs_device_dict.get(cephfs_device_id)
                token_info = self.login_ceph_device(req, cephfs_device_info)
                if token_info.get('access_version') == 'v2':
                    msg = "The Ceph version does not match."
                    LOG.error(msg)
                    raise exc.HTTPForbidden(msg)
                ceph_client_obj = CephClient(
                    host=cephfs_device_info.get('management_ip'),
                    port=int(cephfs_device_info.get('port')),
                    token_id=token_info.get('token'),
                    session_id=token_info.get('session'),
                    access_version=token_info.get('access_version'),
                    global_request_id=global_request_id)
                mon_info = self.get_ceph_config(
                    ceph_client_obj, cephfs_device_info)
                ceph_user_keys = self.get_ceph_key_for_users(
                    ceph_client_obj, cephfs_device_info)
                ceph_clusters = ceph_client_obj.get_clusters()
                product_version = ceph_clusters[0].get('product_version')
                for paas_backend in \
                        paas_backend_data.get(cephfs_device_id, []):
                    paas_enable_list.append(str(paas_backend.get('name')))
                    paas_conf_info = {
                        'name': str(paas_backend.get('name')),
                        'conf_info': {
                            'cluster_type': 'ceph',
                            'enable_fs': 'true',
                            'ceph_manage_ip':
                                str(cephfs_device_info.get('management_ip')),
                            'ceph_manage_port':
                                str(cephfs_device_info.get('port')),
                            'username':
                                str(cephfs_device_info.get('username')),
                            'password': utils.aes_decrypt(
                                cephfs_device_info.get('password')),
                            'clusterID':
                                str(cephfs_device_info.get('cluster_id')),
                            'monitors': str(mon_info),
                            'adminID': str(paas_backend.get('cephx_user')),
                            'adminKey': str(ceph_user_keys.get(
                                paas_backend.get('cephx_user'))),
                            'fsName': str(paas_backend.get('fs_name')),
                            'fspool': str(paas_backend.get('fs_pool')),
                            'product_version': product_version
                        }
                    }
                    if paas_backend.get("storageclass_name"):
                        paas_conf_info["conf_info"]["storageclass_name"] = \
                            str(paas_backend.get("storageclass_name"))
                    paas_sci_driver_list.append(paas_conf_info)
            enabled_csi_driver_dict = {
                'application': 'csi-cephfs', 'key': 'enabled_csi_driver',
                'value': ','.join(paas_enable_list)}
            csi_driver_list_dict = {
                'application': 'csi-cephfs', 'key': 'csi_driver_list',
                'value': json.dumps({'csi_driver': paas_sci_driver_list})}
            if operation == 'update':
                conf_list = [csi_driver_list_dict]
            else:
                conf_list = [enabled_csi_driver_dict, csi_driver_list_dict]
            return conf_list
        except Exception as e:
            msg = "Generate PaaS Backend Config failed. %s" % e
            LOG.error(msg)
            raise exc.HTTPForbidden(msg)

    def update_paas_backends_for_device_update(self, req, device_id):
        filters = {'storage_device': device_id}
        paas_backends_with_device = \
            self.db_api.TableOperator(self.models.PaaSBackend).list(
                req.context, filters, **{})
        try:
            if not paas_backends_with_device:
                LOG.info('There is no PaaS Backend configured storage_device '
                         '%s' % device_id)
                return
            for paas_backend in paas_backends_with_device:
                pass_backend_meta = {'status': 'processing'}
                self.db_api.TableOperator(self.models.PaaSBackend).update(
                    req.context, pass_backend_meta, paas_backend.get('id'))
            cephfs_devices = self.db_api.TableOperator(
                self.models.CephfsDevice).list(req.context)
            db_config_info = self.get_update_backend_meta_and_device_info(
                req, cephfs_devices)
            backend_conf = self.generate_paas_backend_config(
                req, db_config_info.get('backend_generate_info'),
                db_config_info.get('ceph_info'), 'update')
            self.process_paas_backend(req, backend_conf)
            for paas_backend in paas_backends_with_device:
                pass_backend_meta = {'status': 'success'}
                self.db_api.TableOperator(self.models.PaaSBackend).update(
                    req.context, pass_backend_meta, paas_backend.get('id'))
        except Exception as e:
            for paas_backend in paas_backends_with_device:
                pass_backend_meta = {'status': 'failed'}
                self.db_api.TableOperator(self.models.PaaSBackend).update(
                    req.context, pass_backend_meta, paas_backend.get('id'))
            msg = "Update PaaS Backend failed. %s" % e
            LOG.error(msg)
            raise exc.HTTPForbidden(msg)

    def whether_paas_bkd_can_be_deleted(self, delete_backend_names):
        """
        check whether the paas backends can be deleted.
        :param delete_backend_names: paas backends to be deleted
        :return: None/Raise
        """
        paas_bkd_status = self.get_paas_bkd_running_status()
        runing_paas_bkds_name = paas_bkd_status.get("complete", [])
        LOG.info("running paas backends: %s" % runing_paas_bkds_name)
        can_not_deleted_bkds = \
            list(set(runing_paas_bkds_name) & set(delete_backend_names))
        if can_not_deleted_bkds:
            err_msg = "Running paas backends %s can not be deleted." % \
                      can_not_deleted_bkds
            LOG.error(err_msg)
            raise exc.HTTPForbidden(err_msg)

    def get_paas_bkd_running_status(self):
        """
        get paas_bkd_info:
        {
            "csiplugins": [{
                    "name": backend_name, # backend name
                    "type": "ceph", # backend type
                    "volume_count": 30, # used volume count
                    "status": "OK" # ceph cluster status
                }
            ]
        }
        :return: {"complete": ["csi1"], "init": ["csi2"]}
        """
        paas_bkds_status = {"complete": [], "init": []}
        paas_client = PaaSClient()
        paas_bkd_info = paas_client.get_paas_backend_status()
        paas_csiplugins = paas_bkd_info.get("csiplugins", [])
        if not paas_csiplugins:
            return paas_bkds_status
        for csi_info in paas_csiplugins:
            csi_vol_count = csi_info.get("volume_count", 0)
            csi_name = csi_info.get("name", 0)
            if csi_vol_count:
                paas_bkds_status["complete"].append(csi_name)
            else:
                paas_bkds_status["init"].append(csi_name)
        return paas_bkds_status

    def get_paas_tree_config(self, req):
        try:
            paas_client = PaaSClient()
            paas_config = paas_client.get_tree_config()
            return paas_config
        except Exception as e:
            msg = "get paas config tree failed:%s" % e
            LOG.error(msg)
            raise exc.HTTPForbidden(explanation="get config tree failed")

    def check_global_status(
            self, paasclient: Any, conf_version: Any, target: str,
            timeout: int = 180, interval: int = 5) -> None:
        time_cnt = 0
        if not conf_version:
            msg = "no conf_version, skip check."
            LOG.info(msg)
            return
        while True:
            tree_timeout = 0
            configs_status = paasclient.get_global_status()
            for config_status in configs_status.get('subtrees', []):
                treeKeyPath = config_status.get("treeKeyPath", "")
                if treeKeyPath != "status_" + target:
                    continue
                tree_timeout = int(
                    config_status.get('items', {}).
                    get('config_timeout_limit', timeout))
                if int(conf_version) > int(config_status.get('items', {}).get('x-app-conf-version', 0)):  # noqa
                    continue
                if int(config_status.get('items', {}).get('status_code')) != 0:
                    msg = 'paas config conf_version:%s, failed:%s' % \
                        (conf_version, configs_status)
                    raise Exception(msg)
                return
            time_used = time_cnt * interval
            tree_timeout = tree_timeout or timeout
            if time_used > tree_timeout:
                msg = 'out of time, paas config conf_version:%s, failed:%s' % \
                    (conf_version, configs_status)
                raise Exception(msg)
            time_cnt += 1
            time.sleep(interval)

    def update_paas_tree_config(self, req, meta):
        if not is_ntp_meta_legal(meta):
            msg = "ntp config error: %s" % meta
            LOG.error(msg)
            raise exc.HTTPBadRequest(explanation="ntp config error")
        try:
            task_meta = {'target_id': req.params.get('target_id')}
            desc_i18n = utils.generate_i18n_desc(lambda lang: "%s: %s" % (
                utils.trans_i18n(lang, "Update PaaS Config"),
                json.dumps(meta)))
            task = self._create_task_new(req, task_meta, desc_i18n)
            task.status = 'processing'
            name = "update paas config"
            task.name = name
            task.name_i18n = utils.get_i18n_message(req, name)
            task.remote_ip = req.environ.get('HTTP_CLIENT_ADDR', 'N/A')
            task.operate_user = req.environ.get('HTTP_OPERATE_USER', '')
            task.add_and_publish_task(req)
            task.update_and_publish_task(req, progress=30)
            system_mode.validate_paas_system_mode(req)
            paas_client = PaaSClient()
            update_res = paas_client.update_tree_config(meta)
            conf_version = update_res.getheader("x-app-conf-version")
            task.update_and_publish_task(req, progress=60)
            for target in meta:
                self.check_global_status(
                    paas_client, conf_version, target)
            task.status = 'success'
            task.update_and_publish_task(req, progress=100)
            return meta
        except Exception as e:
            msg = "update paas config %s failed:%s" % (meta, e)
            LOG.error(msg)
            task.status = 'failed'
            task.messages = "update config failed"
            task.update_and_publish_task(req, progress=20)
            raise exc.HTTPForbidden(explanation="update config failed")


class PaaSBackendDeserializer(wsgi.JSONRequestDeserializer):
    """Handles deserialization of specific controller method requests."""

    def _deserialize(self, request):
        result = {}
        result['meta'] = utils.get_dict_meta(request)
        return result

    add_paas_backend = _deserialize
    update_paas_backend = _deserialize
    update_paas_tree_config = _deserialize


class PaaSBackendSerializer(wsgi.JSONResponseSerializer):
    """Handles serialization of specific controller method responses."""

    def _response(self, response, result):
        response.status = 201
        response.headers['Content-Type'] = 'application/json'
        body = self.to_json(result)
        response.body = encodeutils.to_utf8(body)
        return response

    add_paas_backend = _response
    update_paas_backend = _response
    get_paas_tree_config = _response
    update_paas_tree_config = _response


def create_resource():
    """Images resource factory method."""
    deserializer = PaaSBackendDeserializer()
    serializer = PaaSBackendSerializer()
    return wsgi.Resource(Controller(), deserializer, serializer)


def is_ipv4(address):
    try:
        ipaddress.IPv4Address(address)
        return True
    except Exception:
        return False


def is_ipv6(address):
    try:
        ipaddress.IPv6Address(address)
        return True
    except Exception:
        return False


def is_ips_legal(ip_str):
    ips = ip_str.split(',')
    for ip in ips:
        if not is_ipv4(ip) and not is_ipv6(ip):
            return False
    return True


def is_ntp_server_legal(meta):
    ntp_server = meta.get('ntp_server', '')
    if ntp_server:
        return is_ips_legal(ntp_server)
    return True


def is_ntp_key_legal(meta):
    ntp_server_key = meta.get('ntp_server_key', '')
    if ntp_server_key:
        return is_keys_legal(ntp_server_key)
    return True


def is_keys_legal(key_str):
    keys = key_str.split(',')
    for key in keys:
        if is_key_invalid(key, keys):
            return False
    return True


def is_key_invalid(key, all_keys):
    if len(key) == 0:
        return False
    key_reg = r'^\d+\s[0-9a-zA-Z]+\s[0-9a-zA-Z\:]+$'
    if not re.match(key_reg, key):
        return True
    key_details = key.split(' ')
    if len(key_details) != 3:
        return True
    for custom_key in all_keys:
        if len(custom_key) == 0:
            continue
        custom_details = custom_key.split(' ')
        if len(custom_details) != 3:
            return True
        if (
                int(key_details[0]) > 65533 or
                int(key_details[0]) == 0 or
                (key_details[0] == custom_details[0] and
                 (key_details[1] != custom_details[1] or
                  key_details[2] != custom_details[2])) or
                (key_details[0] != custom_details[0] and
                 key_details[1] == custom_details[1] and
                 key_details[2] == custom_details[2])
        ):
            return True
    return False


def is_ntp_meta_legal(meta):
    return is_ntp_server_legal(meta) and is_ntp_key_legal(meta)
