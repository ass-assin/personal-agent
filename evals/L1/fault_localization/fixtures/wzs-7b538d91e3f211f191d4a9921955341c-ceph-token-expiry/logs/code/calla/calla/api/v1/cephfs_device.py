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

import uuid
import time
import ast
import netaddr
import re

from oslo_config import cfg
from oslo_log import log as logging
from oslo_utils import encodeutils
from webob import exc
from threading import Thread

from calla import i18n
from calla.common import wsgi, utils
from calla.api import storage_common
from calla.api import common
from calla.api.v1.tasks import Task, in_task
from calla.api.v1 import ceph_device
from paas_lcm.api.paas_backend import Controller as PaasBackendController
from calla.api.v1.clove_storage_common import CloveStorage
from calla.api.v1.storage_config_common import StorageConfigCommon
from calla.api.v1 import storage_device_common
from calla.common.tecsclient import CephClient
from calla.common import exception
from webob.exc import HTTPForbidden, HTTPBadRequest

LOG = logging.getLogger(__name__)
_ = i18n._
_LE = i18n._LE
_LI = i18n._LI
_LW = i18n._LW

CONF = cfg.CONF


class Controller(CloveStorage):
    def __init__(self):
        super(Controller, self).__init__(
            'CephfsDevice', 'cephfs',
            'ceph-fuse ceph-common python3-cephfs')
        self.table_operator = self.db_api.TableOperator(
            self.models.CephfsDevice)
        self.paasbackend_operator = self.db_api.TableOperator(
            self.models.PaaSBackend)
        self.manilabackend_operator = self.db_api.TableOperator(
            self.models.ManilaBackend)

    def get_cephfs_devices(self, req):
        try:
            cephfs_devices = self.db_api.TableOperator(
                self.models.CephfsDevice).list(
                req.context)
            paasbackends = \
                self.db_api.TableOperator(self.models.PaaSBackend).list(
                    req.context)
            manilabackends = self.manilabackend_operator.list(req.context)
            for cephfs_device in cephfs_devices:
                cephfs_device['paasbackends'] = \
                    len([paasbackend for paasbackend in paasbackends
                         if paasbackend.get('storage_device') ==
                         cephfs_device.get('id')])
                cephfs_device['manilabackends'] = \
                    len([manilabackend for manilabackend in manilabackends
                         if manilabackend.get('storage_device') ==
                         cephfs_device.get('id')])
                filters = {
                    'target_id': cephfs_device.get('id'),
                    "action": "join host"
                }
                cephfs_device["join_hosts"] = \
                    self.db_api.TableOperator(self.models.OperateStatus). \
                    list(req.context, filters=filters, **{})
            LOG.info("Get cephfs device successfully!")
            return {'cephfs_devices': cephfs_devices}
        except Exception as e:
            msg = "Get cephfs device failed"
            LOG.exception("%s: %s" % (msg, e))
            raise exc.HTTPInternalServerError(explanation=msg)

    def _get_cephfs_devices(self, context, filters, **params):
        """Get cephfs devices, wrapping in exception if necessary."""
        try:
            return self.table_operator.list(
                context, filters=filters, **params)
        except exception.NotFound:
            LOG.warn(_LW("Invalid marker. Host %(id)s could not be "
                         "found.") % {'id': params.get('marker')})
            msg = _("Invalid marker. Host could not be found.")
            raise exc.HTTPBadRequest(explanation=msg)
        except exception.Forbidden:
            LOG.warn(_LW("Access denied to host %(id)s but returning "
                         "'not found'") % {'id': params.get('marker')})
            msg = _("Invalid marker. Host could not be found.")
            raise exc.HTTPBadRequest(explanation=msg)
        except Exception:
            LOG.exception(_LE("Unable to get cephfs devices"))
            raise

    def _cephfs_device_ip_repeat(self, req, ip):
        msg = ''
        if self._get_cephfs_devices(req.context, {"management_ip": ip}):
            msg = "Server %s has cephfs device" % ip
        return msg

    def repeat_cephfs_device(self, req, cephfs_device):
        msg = self._cephfs_device_ip_repeat(req,
                                            cephfs_device.get('management_ip'))
        if not msg:
            device_name = cephfs_device.get('device_name')
            device_check_msg = \
                storage_device_common.check_storage_device_repeat(
                    req, device_name)
            if device_check_msg:
                msg += device_check_msg
        if msg:
            LOG.info(msg)
        return msg

    def login_cephfs_mgt_node(self, req, meta):
        """Login CEPH Manage Node

        :param req: the Request object coming from the wsgi layer
        :retval a mapping of the following form::

            {"session_id": session_id, "token_id": token_id}

        Where token is a sequence of mappings containing
        all host model fields.
        """
        required_params = ['ip', 'username', 'password']
        for param in required_params:
            if not meta.get(param, ''):
                msg = "Request does not have %s!" % param
                LOG.error(msg)
                raise HTTPBadRequest(msg)

        try:
            netaddr.IPNetwork(meta.get('ip'))
        except Exception:
            msg = "the ip %s is invalid" % meta.get('ip')
            LOG.error(msg)
            raise exc.HTTPBadRequest(msg)
        msg = self._cephfs_device_ip_repeat(req, meta.get('ip'))
        if msg:
            LOG.info(msg)
            return {'repeat': True, 'repeat_msg': msg}

        common.validate_username(meta.get('username', ''))
        meta['password'] = utils.rsa_decrypt(req, meta.get('password', ''))
        common.validate_password(meta['password'])

        return ceph_device.Controller().get_ceph_mgt_node_login_info(req, meta)

    def _wait_for_task_stable(self, client_obj, request_id, timeout=300):
        """
        For an asynchronous interface, needs to query the state of the task.
        Raise exception when timeout or fails.
        """
        count = 0
        query_period = 10  # 10 seconds
        while True:
            count += 1
            if count * query_period >= timeout:
                msg = "query task process timeout. request_id: %s" % request_id
                raise exc.HTTPBadRequest(msg)
            result = client_obj.query_ceph_task_progress(request_id)
            LOG.debug("process result %s" % result)
            if result["error"]:
                msg = "task failed. request_id: %s" % request_id
                raise exc.HTTPBadRequest(msg)
            if result["state"] == "complete":
                return
            time.sleep(query_period)

    def create_ceph_client_users(self, user_list, client_obj, cephfs_device):
        fsid = cephfs_device.get("cluster_id", "")
        device_name = cephfs_device.get("device_name", "")
        for user in user_list:
            try:
                result = client_obj.add_ceph_client_access_user(
                    fsid, device_name, {"name": user})
                request_id = result.get('request_id')
                if request_id:
                    self._wait_for_task_stable(client_obj, request_id)
            except Exception as e:
                msg = "add user %s failed %s" % (user, e)
                LOG.error(msg)
                raise HTTPForbidden(msg)

    def _create_cephfs_device_bin(self, req, meta):
        required_params = ['token', 'session', 'cephfs_device',
                           'access_version']
        for param in required_params:
            if not meta.get(param, ''):
                msg = "Request does not have %s!" % param
                LOG.error(msg)
                raise HTTPForbidden(msg)
        cephfs_device = meta['cephfs_device']
        token = meta['token']
        session = meta['session']
        access_v = meta['access_version']
        global_request_id = req.environ.get('HTTP_X_OPENSTACK_REQUEST_ID', '')
        LOG.info("_create_cephfs_device_bin access_version: %s" % access_v)
        # create ceph device by ceph rest api
        try:
            client_obj = CephClient(host=cephfs_device.get('management_ip'),
                                    port=int(cephfs_device.get('port')),
                                    token_id=token, access_version=access_v,
                                    session_id=session,
                                    global_request_id=global_request_id)
            fsid = cephfs_device['cluster_id']
            device_name = cephfs_device['device_name']
            cephx_user = cephfs_device.get('cephx_user', '')
            cephx_user = cephx_user.split(',')
            if "v3" == access_v:
                try:
                    client_obj.register_app_on_ceph(fsid, device_name)
                    msg = "register %s on ceph successfully." % device_name
                    LOG.info(msg)
                except Exception as e:
                    msg = "register %s on ceph failed. %s" % (device_name, e)
                    LOG.error(msg)
                    raise exc.HTTPBadRequest(msg)
                add_user_failed = False
                err_msg = ""
                users_info = [{"name": user} for user in cephx_user]
                for user in users_info:
                    try:
                        result = client_obj.add_ceph_client_access_user(
                            fsid, device_name, user)
                        request_id = result.get('request_id')
                        # If the user already exists, it is a synchronization
                        # interface and does not return requestid.
                        if request_id:
                            self._wait_for_task_stable(client_obj, request_id)
                    except Exception as e:
                        add_user_failed = True
                        err_msg = "add user %s to ceph failed, %s" % (user, e)
                        LOG.warn(err_msg)
                        break
                if add_user_failed:
                    LOG.info("add usrs for %s failed, delete app and "
                             "users" % device_name)
                    result = client_obj.unregister_app_on_ceph(
                        fsid, device_name, force=True)
                    if isinstance(result, dict) and result.get('request_id'):
                        request_id = result.get('request_id')
                        self._wait_for_task_stable(client_obj, request_id)
                    raise HTTPForbidden(err_msg)
            else:
                err_msg = "Creat ceph device failed. Invalid access " \
                          "version %s." % access_v
                LOG.error(err_msg)
                raise HTTPForbidden(err_msg)
        except Exception as e:
            if isinstance(e, exception.Invalid):
                msg = getattr(e, 'msg', '{}')
                msg = ast.literal_eval(msg)
                msg = msg.get('en', '')
            else:
                msg = "create ceph device failed"
            LOG.error("%s: %s", msg, e)
            raise HTTPForbidden(msg)

        # insert to db
        values = {
            "status": "init"
        }
        values.update(cephfs_device)
        values['password'] = utils.rsa_decrypt(req, values['password'])
        values['password'] = utils.aes_encrypt(values['password'])
        values['secret_uuid'] = str(uuid.uuid4())
        try:
            self.table_operator.add(req.context, values)
        except Exception as e:
            msg = "create ceph device failed"
            LOG.error("%s: %s", msg, e)
            raise HTTPForbidden(msg)

    def create_cephfs_device_bin(self, req, meta, task_id):
        task = Task()
        task.id = task_id
        try:
            if (meta.get('cephfs_device', {}).get('manufacture',
                                                  'ZTE_CloveStorage')
                    or 'ZTE_CloveStorage') == 'ZTE_CloveStorage':
                meta['cephfs_device']['manufacture'] = 'ZTE_CloveStorage'
                self._create_cephfs_device_bin(req, meta)
            elif meta.get('ceph_device', {}).get(
                    'manufacture') == 'INSPUR_AS13000':
                msg = "Current device of manufacture is not supported."
                LOG.info(msg)
        except Exception as e:
            msg = "create cephfs device failed"
            task.status = "failed"
            task.messages = msg
            LOG.exception("%s: %s", msg, e)
        else:
            task.status = "success"
        finally:
            task.update_and_publish_task(req)
        return

    @in_task(name="Add CephFS Device")
    def create_cephfs_device_thread(self, req, meta):
        task = Task()
        task.id = str(uuid.uuid4())
        task.desc = utils.get_i18n_message(req, "Device Name") + ": " \
            + meta.get('cephfs_device', {}).get("device_name") + "," \
            + utils.get_i18n_message(req, "Cephx User") + ": " \
            + meta.get('cephfs_device', {}).get('cephx_user')
        task.target_id = meta.get('target_id', '')
        task.status = 'processing'
        thread = Thread(target=self.create_cephfs_device_bin,
                        args=(req, meta, task.id))
        thread.setDaemon(True)
        thread.start()
        return task

    def create_cephfs_device(self, req, meta):
        cephfs_device = meta.get("cephfs_device")
        self._validate_params(cephfs_device)
        repeat_msg = self.repeat_cephfs_device(req, cephfs_device)
        if repeat_msg:
            return {'repeat': True, 'repeat_msg': repeat_msg, 'task_id': ''}
        task = self.create_cephfs_device_thread(req, meta)
        return task

    def _validate_params(self, meta):
        required_params = ["cluster_id", "manufacture",
                           "cephx_user", "device_name",
                           "management_ip", "password",
                           "username"]
        for param in required_params:
            if not meta.get(param, None):
                msg = "param {} is necessary.".format(param)
                LOG.error(msg)
                raise exc.HTTPBadRequest(msg)
        if not utils.is_uuid_like(meta.get("cluster_id")):
            msg = "The id %s must be a vaild cluster_id" % meta.get("cluster_id")
            LOG.error(msg)
            raise exc.HTTPBadRequest(msg)
        if meta.get('manufacture') != 'ZTE_CloveStorage':
            msg = "ZTE_CloveStorage is the only supported manufacturer "
            LOG.error(msg)
            raise exc.HTTPBadRequest(msg)
        try:
            netaddr.IPNetwork(meta.get('management_ip'))
        except Exception:
            msg = "management_ip is invalid"
            LOG.error(msg)
            raise exc.HTTPBadRequest(explanation=msg)
        common.check_device_name(meta.get('device_name'), 125)
        common.validate_username(meta.get('username', ''))
        self._check_cephx_user(meta.get('cephx_user'))

    def _check_cephx_user(self, cephx_user):
        user_names = cephx_user.split(',')
        if len(user_names) > 10:
            msg = "Number of cephx_user cannot exceed 10"
            LOG.error(msg)
            raise exc.HTTPBadRequest(explanation=msg)
        if len(set(user_names)) != len(user_names):
            msg = "Cephx_user must be unique"
            LOG.error(msg)
            raise exc.HTTPBadRequest(explanation=msg)
        valid_username_pattern = r'^[a-zA-Z0-9][a-zA-Z0-9_-]*[a-zA-Z0-9]$'
        for user_name in user_names:
            if len(user_name) > 125:
                msg = "Cephx_user %s exceeds maximum length of 125 characters"\
                      % user_name
                LOG.error(msg)
                raise exc.HTTPBadRequest(explanation=msg)
            if not re.match(valid_username_pattern, user_name):
                msg = "Invalid cephx_user %s" % user_name
                LOG.error(msg)
                raise exc.HTTPBadRequest(explanation=msg)

    def check_if_cephfs_forbidden_delete(self, req, cephfs_device):
        if getattr(cephfs_device, "status", '') == "processing":
            msg = "Ceph device %s is installing, Forbidden delete!" % \
                  cephfs_device["device_name"]
            LOG.error(msg)
            raise HTTPForbidden(msg)
        # If paas backends has cephfs device, Forbidden delete.
        filters = {'storage_device': cephfs_device["id"]}
        paas_backends = self.paasbackend_operator.list(
            req.context, filters=filters, **{})
        manila_backends = self.manilabackend_operator.list(
            req.context, filters=filters, **{})
        if paas_backends or manila_backends:
            msg = "Cephfs device %s has backends, Forbidden delete!" % \
                  cephfs_device["device_name"]
            LOG.error(msg)
            raise HTTPForbidden(msg)

    def _delete_cephfs_client_access_users(self, client_obj, cephfs_device):
        """
        Delete cephx users.
        """
        client_users = cephfs_device["cephx_user"].split(',')
        client_users = \
            client_users + cephfs_device["distribute_failed_user"].split(',') \
            if cephfs_device.get('distribute_failed_user') else client_users
        fsid = cephfs_device["cluster_id"]
        device_name = cephfs_device["device_name"]
        for user in client_users:
            result = client_obj.delete_ceph_client_access_user(
                fsid, device_name, user)
            if isinstance(result, dict) and result.get('request_id'):
                request_id = result['request_id']
                self._wait_for_task_stable(client_obj, request_id)

    def _delete_cephfs_device_bin(self, req, cephfs_device):
        self.check_if_cephfs_forbidden_delete(req, cephfs_device)
        # load ceph server
        try:
            meta = {"port": cephfs_device["port"],
                    "ip": cephfs_device["management_ip"],
                    "username": cephfs_device["username"],
                    "password": utils.aes_decrypt(cephfs_device["password"])}
            login_info = ceph_device.Controller().get_ceph_mgt_node_login_info(
                req, meta)
        except Exception as e:
            msg = "login ceph manage node failed.%s" % e
            LOG.error(msg)
            raise HTTPForbidden(msg)
        try:
            access_v = login_info['access_version']
            global_request_id = req.environ.get('HTTP_X_OPENSTACK_REQUEST_ID',
                                                '')
            ceph_client_obj = CephClient(host=cephfs_device["management_ip"],
                                         port=int(cephfs_device["port"]),
                                         token_id=login_info['token'],
                                         session_id=login_info['session'],
                                         access_version=access_v,
                                         global_request_id=global_request_id)
            fsid = cephfs_device["cluster_id"]
            device_name = cephfs_device["device_name"]
            if access_v == "v3":
                # Before deleting a device, clear its users.
                self._delete_cephfs_client_access_users(ceph_client_obj,
                                                        cephfs_device)
                ceph_client_obj.unregister_app_on_ceph(fsid, device_name)
            else:
                err_msg = "Delete cephfs device failed. Invalid access " \
                          "version %s." % access_v
                LOG.error(err_msg)
                raise HTTPForbidden(err_msg)
        except Exception as e:
            msg = "Delete cephfs device failed.%s" % e
            LOG.error(msg)
            raise HTTPForbidden(msg)
        filters = {
            "target_id": cephfs_device["id"],
            "action": "join host"
        }
        operate_status_list = self.operate_status_tb.list(
            req.context, filters=filters, **{})
        for operate_status in operate_status_list:
            self.operate_status_tb.destroy(req.context, operate_status["id"])
        self.table_operator.destroy(req.context, cephfs_device["id"])
        return

    def delete_cephfs_device_bin(self, req, cephfs_device, task_id):
        task = Task()
        task.id = task_id
        try:
            if cephfs_device.get("manufacture") == "ZTE_CloveStorage":
                self._delete_cephfs_device_bin(req, cephfs_device)
            task.status = "success"
        except Exception as e:
            task.status = "failed"
            msg = "delete cephfs device failed"
            LOG.exception("%s: %s", msg, e)
            task.messages = msg
        finally:
            task.update_and_publish_task(req)
        return

    @in_task(name="Delete CephFS Device")
    def delete_cephfs_device(self, req, target_id, device_id):
        cephfs_device = self.table_operator.get(req.context, device_id)
        if cephfs_device is None:
            msg = "no cephFS Device found with ID %s" % device_id
            LOG.error(msg)
            raise HTTPBadRequest(explanation=msg)
        task = Task()
        task.id = str(uuid.uuid4())
        task.desc = utils.get_i18n_message(req, "Device Name") + ": " + \
            cephfs_device["device_name"]
        task.target_id = target_id
        task.status = 'processing'
        thread = Thread(target=self.delete_cephfs_device_bin,
                        args=(req, cephfs_device, task.id))
        thread.setDaemon(True)
        thread.start()
        return task

    def delete_cephfs_devices(self, req):
        required_params = ['id']
        for param in required_params:
            if not req.params.get(param, ''):
                msg = "Request does not have %s!" % param
                LOG.error(msg)
                raise HTTPBadRequest(msg)
        # get target id
        cloud_table_operator = self.db_api.TableOperator(self.models.Cloud)
        clouds = cloud_table_operator.list(req.context)
        target_id = clouds[0]["id"] if clouds else ''
        id_list = req.params.get('id', '').split(",")
        for id in id_list:
            self.delete_cephfs_device(req, target_id, id)
        return dict(result=True)

    def get_ceph_client_obj(self, req, cephfs_device):
        data = {"port": cephfs_device["port"],
                "ip": cephfs_device["management_ip"],
                "username": cephfs_device["username"],
                "password": utils.aes_decrypt(cephfs_device["password"])}
        login_info = ceph_device.Controller().get_ceph_mgt_node_login_info(
            req, data)
        global_request_id = req.environ.get('HTTP_X_OPENSTACK_REQUEST_ID', '')
        client_obj = CephClient(host=cephfs_device["management_ip"],
                                port=int(cephfs_device["port"]),
                                token_id=login_info['token'],
                                session_id=login_info['session'],
                                access_version=login_info['access_version'],
                                global_request_id=global_request_id)
        return client_obj

    def generate_failed_or_unreachable_info(self, failed_info, msg):
        for host_ip in failed_info:
            msg += '%s: %s ' % (host_ip, failed_info.get(host_ip))
        return msg

    def get_failed_hosts_info(self, result_info):
        err_msg = ''
        if result_info.get('status') == 'success':
            return err_msg
        if result_info.get('failed_host_info', {}):
            err_msg += self.generate_failed_or_unreachable_info(
                result_info['failed_host_info'], err_msg)
        if result_info.get('unreachable_host_info', {}):
            err_msg += self.generate_failed_or_unreachable_info(
                result_info['unreachable_host_info'], err_msg)
        return err_msg

    def distribute_changed_user_keyring(
            self, req, client_obj, cephfs_device_info, changed_users,
            redistribute=False):
        distribute_failed_user = cephfs_device_info.get(
            'distribute_failed_user', '')
        try:
            filters = {
                "target_id": cephfs_device_info.get('id'),
                "action": 'join host'
            }
            operate_status_list = \
                self.operate_status_tb.list(req.context, filters=filters, **{})
            operate_host_ids = \
                [operate_status.host_id for operate_status in
                 operate_status_list if operate_status.status == 'success']
            if not operate_host_ids:
                LOG.info('There is no host joined to CephFS Device %s, '
                         'no need to distribute keyring for changed users' %
                         cephfs_device_info.get('device_name'))
                return
            columns = 'id,ssh_ip,ssh_user,ssh_pwd,name,roles_name,node_type'
            host_list = self.db_api.column_hosts_get(req.context, columns)
            host_list = list(filter(
                lambda x: x["id"] in operate_host_ids, host_list))
            if not host_list:
                LOG.info('No host in db need to distribute keyring for '
                         'changed users')
                return
            ansible_result = storage_common.distribute_ceph_keyring_for_hosts(
                req, cephfs_device_info, host_list, client_obj,
                changed_users=','.join(changed_users))
            result_msg = self.get_failed_hosts_info(ansible_result)
            if result_msg:
                LOG.error(result_msg)
                raise HTTPForbidden(result_msg)
            else:
                failed_user = distribute_failed_user.split(',') if \
                    distribute_failed_user else []
                if (failed_user and
                        list(set(changed_users) & set(failed_user))):
                    failed_user = \
                        list(set(failed_user).difference(set(changed_users)))
                    self.table_operator.update(
                        req.context, {"distribute_failed_user": ','.join(
                            failed_user)}, cephfs_device_info.get('id'))
        except Exception as e:
            if not redistribute:
                failed_user = \
                    distribute_failed_user + ',' + ','.join(changed_users) if \
                    distribute_failed_user else ','.join(changed_users)
                self.table_operator.update(
                    req.context, {"distribute_failed_user": failed_user},
                    cephfs_device_info.get('id'))
            msg = 'Distribute keyring failed: %s' % e
            LOG.error(msg)
            raise HTTPForbidden(msg)

    def check_user_repeat(self, changed_user, cephfs_device):
        cephx_user = cephfs_device["cephx_user"].split(',')
        distribute_failed_user = \
            cephfs_device['distribute_failed_user'].split(',') if \
            cephfs_device.get('distribute_failed_user') else []
        for user in changed_user:
            if user in cephx_user + distribute_failed_user:
                msg = "user %s already exists" % user
                LOG.error(msg)
                raise HTTPForbidden(msg)

    def update_cephfs_device_thread(self, req, id, meta, task_id):
        task = Task()
        task.id = task_id
        try:
            cephfs_device = self.table_operator.get(req.context, id)
            login_info_changed = False
            username = cephfs_device['username']
            password = utils.aes_decrypt(cephfs_device['password'])
            management_ip = cephfs_device['management_ip']
            if meta.get("new_password"):
                login_info_changed = True
                password = utils.rsa_decrypt(req, meta["new_password"])
            if meta.get("username") and meta["username"] != username:
                login_info_changed = True
                username = meta["username"]
            if meta.get("management_ip") and \
                    meta["management_ip"] != management_ip:
                login_info_changed = True
                management_ip = meta["management_ip"]
            if login_info_changed:
                data = {"port": cephfs_device["port"],
                        "ip": management_ip,
                        "username": username,
                        "password": password}
                ceph_device.Controller().get_ceph_mgt_node_login_info(req, data)
                values = {"username": username,
                          "password": utils.aes_encrypt(password),
                          "management_ip": management_ip}
                self.table_operator.update(req.context, values, id)
                PaasBackendController().update_paas_backends_for_device_update(
                    req, id)
            if meta.get('device_name'):
                values = {"device_name": meta.get('device_name')}
                self.table_operator.update(req.context, values, id)
            if meta.get('add_cephx_user'):
                storage_common.check_whether_other_join_hosts_processing(req)
                cephfs_device = self.table_operator.get(req.context, id)
                self.check_user_repeat(meta["add_cephx_user"], cephfs_device)
                client_obj = self.get_ceph_client_obj(req, cephfs_device)
                self.create_ceph_client_users(
                    meta["add_cephx_user"], client_obj, cephfs_device)
                self.distribute_changed_user_keyring(
                    req, client_obj, cephfs_device, meta["add_cephx_user"])
                cephx_user = (cephfs_device["cephx_user"] + ',' +
                              ','.join(meta["add_cephx_user"]))
                LOG.info("cephx_user: %s" % cephx_user)
                self.table_operator.update(
                    req.context, {"cephx_user": cephx_user}, id)
        except Exception as e:
            msg = "Update cephfs device failed.%s" % e
            LOG.error(msg)
            task.status = "failed"
            task.messages = "%s" % e
        else:
            task.status = "success"
        finally:
            task.update_and_publish_task(req)

    @in_task(name="Update CephFS Device")
    def update_cephfs_device(self, req, id, meta):
        task = Task()
        task.id = str(uuid.uuid4())
        task.desc = utils.get_i18n_message(req, "Update CephFS Device")
        task.target_id = meta.get('target_id', '')
        task.status = 'processing'
        thread = Thread(target=self.update_cephfs_device_thread,
                        args=(req, id, meta, task.id))
        thread.setDaemon(True)
        thread.start()
        return task

    def join_cephfs_hosts(self, req, meta):
        self.join_hosts(req, meta)

    def _get_join_hosts_required_parameter(self):
        return ['device_id', 'hosts']

    def _update_config(self, req, ceph_info, host_list, **kwargs):
        ceph_client_obj = kwargs['token_info'].get('ceph_client_obj')
        host_list = self._distribute_ceph_config(
            req, ceph_info, host_list, ceph_client_obj,
            kwargs['task_status_list'], kwargs['progress'])
        if not host_list:
            return []
        host_list = self._distribute_ceph_keyring(
            req, ceph_info, host_list, ceph_client_obj,
            kwargs['task_status_list'], kwargs['progress'])
        return host_list

    def distribute_keyring_file_thread_bin(self, req, cephfs_device, task_id):
        progress = '20'
        try:
            LOG.info('Begin to redistribute keyring file')
            task = Task()
            task.id = task_id
            client_obj = self.get_ceph_client_obj(req, cephfs_device)
            distribute_failed_user = \
                cephfs_device['distribute_failed_user'].split(',')
            self.distribute_changed_user_keyring(
                req, client_obj, cephfs_device, distribute_failed_user,
                redistribute=True)
            cephx_user = cephfs_device['cephx_user'] + ',' + cephfs_device[
                'distribute_failed_user']
            self.table_operator.update(
                req.context, {"cephx_user": cephx_user},
                cephfs_device.get('id'))
            LOG.info('Redistribute keyring file successfully')
            progress = 100
            task.status = 'success'
        except Exception as e:
            msg = 'Redistribute keyring file failed: %s' % e
            LOG.error(msg)
            task.messages = msg
            task.status = 'failed'
        finally:
            task.update_and_publish_task(req, progress=progress)

    def check_required_params(self, required_params, meta):
        for param in required_params:
            if not meta.get(param, None):
                msg = "param {} is necessary.".format(param)
                raise exc.HTTPBadRequest(msg)

    @in_task("Distribute Keyring File")
    def distribute_keyring_file(self, req, meta):
        self.check_required_params(['device_id'], meta)
        storage_common.check_whether_other_join_hosts_processing(req)
        clouds = self.db_api.TableOperator(self.models.Cloud).list(req.context)
        target_id = clouds[0]["id"] if clouds else ''
        cephfs_device = self.table_operator.get(
            req.context, meta.get('device_id'))
        if not cephfs_device.get('distribute_failed_user'):
            LOG.warning('There is no distribute_failed_user for device %s'
                        % cephfs_device.get('device_name'))
            return
        task = Task()
        task.target_id = target_id
        task.id = str(uuid.uuid4())
        task.status = 'processing'
        descs = [utils.get_i18n_message(req, 'name'), ": ",
                 cephfs_device.get('device_name')]
        task.desc = ''.join(descs)
        thread = Thread(
            target=self.distribute_keyring_file_thread_bin,
            args=(req, cephfs_device, task.id))
        thread.setDaemon(True)
        thread.start()
        return task

    def update_cephfs_storage_config(self, req, id, meta):
        self.update_storage_config(req, id, meta)

    def _get_need_update_backend_hosts(self, req, host_list):
        return common.get_hosts_with_role(req, host_list, 'controller_manila')

    def _update_backend_conf_for_role_hosts(self, req, ceph_info, host_list):
        if not StorageConfigCommon.get_device_related_backends(
                req, ceph_info, self.manilabackend_operator):
            LOG.warning('There is no cephfs related manila backends, '
                        'no need to update manila conf')
            return
        try:
            config_item = {
                "name": "manila backend push",
                "tags": ['update_mon_ip'],
                "params": {}
            }
            utils.execute_ansible_playbook(config_item, host_list)
        except Exception as e:
            msg = "Update manila conf failed: %s" % e
            LOG.error(msg)
            raise HTTPForbidden(explanation=msg, request=req)

    def update(self, req, id, body):
        update_metas = {}
        support_update_keys = ['cluster_name']
        for key in body:
            if key not in support_update_keys:
                continue
            update_metas[key] = body[key]
        if not id or not update_metas:
            msg = "id or update_meta is none, not need update"
            LOG.error(msg)
            raise exc.HTTPBadRequest(explanation=msg)
        try:
            self.db_api.TableOperator(self.models.CephfsDevice).update(
                req.context, update_metas, id)
        except Exception as e:
            msg = 'update cephfs device failed.%s' % e
            LOG.error(msg)
            raise exc.HTTPBadRequest(explanation=msg)

    def index(self, req):
        try:
            return self.db_api.TableOperator(
                self.models.CephfsDevice).list(req.context)
        except Exception as e:
            msg = 'get cephfs devices failed.%s' % e
            LOG.error(msg)
            raise exc.HTTPBadRequest(explanation=msg)


class CephfsDeviceDeserializer(wsgi.JSONRequestDeserializer):
    """Handles deserialization of specific controller method requests."""

    def _deserialize(self, request):
        result = {}
        result['meta'] = utils.get_dict_meta(request)
        return result

    login_cephfs_mgt_node = _deserialize
    create_cephfs_device = _deserialize
    update_cephfs_device = _deserialize
    join_cephfs_hosts = _deserialize
    distribute_keyring_file = _deserialize
    update_cephfs_storage_config = _deserialize


class CephfsDeviceSerializer(wsgi.JSONResponseSerializer):
    """Handles serialization of specific controller method responses."""

    def _response(self, response, result):
        response.status = 201
        response.headers['Content-Type'] = 'application/json'
        body = self.to_json(result)
        response.body = encodeutils.to_utf8(body)
        return response

    create_cephfs_device = _response
    login_cephfs_mgt_node = _response
    join_cephfs_hosts = _response
    distribute_keyring_file = _response
    update_cephfs_storage_config = _response


def create_resource():
    """Images resource factory method."""
    deserializer = CephfsDeviceDeserializer()
    serializer = CephfsDeviceSerializer()
    return wsgi.Resource(Controller(), deserializer, serializer)
