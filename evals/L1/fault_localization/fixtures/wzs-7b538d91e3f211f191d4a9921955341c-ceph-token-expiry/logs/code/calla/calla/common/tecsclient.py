# Copyright 2013 OpenStack Foundation
# All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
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
Simple client class to speak with any RESTful service that implements
the Glance Registry API
"""
import copy
import uuid
import os
import random
import json
import time
import ssl
import socket
import six
from oslo_serialization import jsonutils
from oslo_log import log as logging
from oslo_utils import excutils
from oslo_config import cfg
from calla.common import aes
from oslo_utils import timeutils
from calla.common.client import BaseClient
from calla.common.keystone_base_client import KeystoneBaseClient
from calla.common import exception
from calla.common import utils
from calla import i18n
from calla.api import common
import calla.db
import webob
from calla.context import RequestContext
from retrying import retry

LOG = logging.getLogger(__name__)
CONF = cfg.CONF

_LE = i18n._LE
_LI = i18n._LI

pass_opts = [
    cfg.StrOpt('password', default="",
               help='Password of daisy in tecs keystone.'),
]
CONF.register_opts(pass_opts)
EXPIRES_AHEAD = 300


def convert_str_to_bytes(s):
    if six.PY3:
        return bytes(s.encode('utf-8'))
    else:
        return bytes(s)


def convert_bytes_to_str(s):
    if six.PY3:
        return str(s, encoding="utf-8")
    else:
        return str(s)


def _retry_on_exc(exc):
    chpwd_flag = ('The password needs to be changed '
                  'upon next login for user')
    if chpwd_flag in utils.exception_to_str(exc):
        return False
    if isinstance(exc, exception.ServiceUnavailable):
        LOG.warn("Client ServiceUnavailable error. Retrying...")
        return True
    if isinstance(exc, exception.UnexpectedStatus):
        LOG.warn("Client UnexpectedStatus error. Retrying...")
        return True
    return isinstance(exc, Exception)


class TecsClient(BaseClient):
    """
    A client base class for tecs component.
    """

    # The private key
    TECS_KEY_FILE = "/var/lib/calla/certificate/clientkey.pem"
    TECS_CERT_FILE = "/var/lib/calla/certificate/client.pem"  # The public key
    key_file = TECS_KEY_FILE if os.path.exists(TECS_KEY_FILE) else None
    cert_file = TECS_CERT_FILE if os.path.exists(TECS_CERT_FILE) else None

    def __init__(self, host, port, key_file=None, cert_file=None,
                 timeout=None, use_ssl=True, insecure=False,
                 configure_via_auth=False, global_request_id='',
                 identity_headers=None, **kwargs):
        self.identity_headers = identity_headers
        self.global_request_id = global_request_id
        BaseClient.__init__(self, host=host, port=port, timeout=timeout,
                            use_ssl=use_ssl, key_file=key_file,
                            cert_file=cert_file, insecure=insecure,
                            configure_via_auth=configure_via_auth)

    def do_request(self, method, action, **kwargs):
        try:
            kwargs['headers'] = kwargs.get('headers', {})
            kwargs['headers'].update(self.identity_headers or {})
            kwargs['headers'].update(
                {'X-OPENSTACK-REQUEST-ID': self.global_request_id})
            LOG.info(self.global_request_id)
            res = super(TecsClient, self).do_request(method,
                                                     action,
                                                     **kwargs)
            status = res.status
            msg = ("Nova request %(method)s %(action)s HTTP %(status)s"
                   " request id %(request_id)s" %
                   {'method': method, 'action': action,
                    'status': status, 'request_id': self.global_request_id})
            LOG.debug(msg)

        except Exception as exc:
            with excutils.save_and_reraise_exception():
                exc_name = exc.__class__.__name__
                LOG.exception(_LE("Tecs client request %(method)s "
                                  "%(action)s raised %(exc_name)s"),
                              {'method': method, 'action': action,
                               'exc_name': exc_name})
        return res

    @retry(retry_on_exception=_retry_on_exc, wait_fixed=10000,
           stop_max_attempt_number=15)
    def get_keystone_token(self, password='', username='daisy',
                           project='services'):
        """
        Get keystone token
        """
        daisy_user = username
        daisy_pass = password if password else CONF.password
        daisy_project = project

        if not daisy_pass:
            daisy_user = "admin"
            daisy_pass = "keystone"
            daisy_project = "admin"

        headers = {
            'Content-Type': 'application/json',
        }
        body = {
            "auth": {
                "identity": {
                    "methods": ["password"],
                    "password": {
                        "user": {
                            "name": daisy_user,
                            "domain": {"id": "default"},
                            "password": daisy_pass
                        }
                    }
                },
                "scope": {
                    "project": {
                        "name": daisy_project,
                        "domain": {"id": "default"}
                    }
                }
            }
        }
        res = self.do_request("POST", "/v3/auth/tokens",
                              body=jsonutils.dumps(body), headers=headers)
        # Registry returns a JSONified dict(image=image_info)
        data = jsonutils.loads(res.read())
        id = res.getheader('X-Subject-Token')

        return [data, id]


class KeystoneClient(KeystoneBaseClient):
    DEFAULT_PORT = 5000

    def __init__(self, host=None, port=None, use_ssl=True, insecure=True,
                 identity_headers=None, global_request_id='', **kwargs):
        """
        """
        # NOTE (dprince): by default base client overwrites host and port
        # settings when using keystone. configure_via_auth=False disables
        # this behaviour to ensure we still send requests to the Registry API
        self.identity_headers = identity_headers
        self.global_request_id = global_request_id
        super(KeystoneClient, self).__init__(
            host, port, use_ssl=use_ssl, insecure=insecure,
            configure_via_auth=False, key_file=None,
            global_request_id=self.global_request_id,
            cert_file=None, **kwargs)

    @staticmethod
    def refresh_token(func):
        def wrapper(self, *args, **kwargs):
            expires_time = timeutils.normalize_time(
                timeutils.parse_isotime(self.token_expired_at))
            cur_time = timeutils.utcnow()
            run_time = timeutils.datetime.timedelta(seconds=EXPIRES_AHEAD)
            if (cur_time + run_time) >= expires_time:
                tokens = \
                    self.get_keystone_token(
                        self.password, self.username, self.project)
                self.token_id = tokens[1]
                self.token_expired_at = tokens[0].get('token', {}).get(
                    'expires_at')
            return func(self, *args, **kwargs)

        return wrapper

    def do_request(self, method, action, **kwargs):
        try:
            kwargs['headers'] = kwargs.get('headers', {})
            kwargs['headers'].update(self.identity_headers or {})
            kwargs['headers'].update(
                {'X-OPENSTACK-REQUEST-ID': self.global_request_id})
            tmp_kwargs = copy.deepcopy(kwargs)
            if 'retry_times' in tmp_kwargs:
                del tmp_kwargs['retry_times']
            res = super(KeystoneClient, self).do_request(method,
                                                         action,
                                                         **tmp_kwargs)
            status = res.status
            request_id = res.getheader('x-openstack-request-id')
            msg = ("Keystone request %(method)s %(action)s HTTP %(status)s"
                   " request id %(request_id)s" %
                   {'method': method, 'action': action,
                    'status': status, 'request_id': request_id})
            LOG.debug(msg)
        except exception.BAD_GATEWAY:
            time.sleep(2)
            if 'retry_times' in kwargs:
                if kwargs['retry_times'] < 30:
                    kwargs['retry_times'] += 1
                else:
                    raise Exception('bad gateway more than 1 minute')
            else:
                kwargs['retry_times'] = 1
            return self.do_request(method, action, **kwargs)
        except Exception as exc:
            with excutils.save_and_reraise_exception():
                exc_name = exc.__class__.__name__
                LOG.exception(_LE("Keystone client request %(method)s "
                                  "%(action)s raised %(exc_name)s"),
                              {'method': method, 'action': action,
                               'exc_name': exc_name})
                # LOG.error("kwargs is: %s" % kwargs)
        return res

    def get_configs(self, token_id, endpoint):
        headers = {
            'User-Agent': 'python-keystoneclient',
            'Accept': 'application/json',
            'X-Auth-Token': token_id
        }
        params = {
            'include_default': 'true'
        }
        res = self.do_request(
            "GET", "%s/domains/default/config/security_compliance"
                   % endpoint, headers=headers, params=params)
        config = jsonutils.loads(res.read()).get('config', [])
        return config

    def set_configs(self, token_id, endpoint, params):
        headers = {
            'User-Agent': 'python-keystoneclient',
            'Accept': 'application/json',
            'X-Auth-Token': token_id
        }
        res = self.do_request("PATCH", "%s/domains/default/config" % endpoint,
                              headers=headers, body=jsonutils.dumps(params)
                              )
        config = jsonutils.loads(res.read()).get('config', [])
        return config

    def get_user_by_name(self, token_id, endpoint, user_name):
        headers = {
            'User-Agent': 'python-keystoneclient',
            'Accept': 'application/json',
            'X-Auth-Token': token_id
        }
        params = {'name': user_name}
        res = self.do_request("GET", "%s/users" % endpoint,
                              headers=headers, params=params)
        user = jsonutils.loads(res.read()).get('users', [])
        return user

    def get_domains(self, token_id, endpoint):
        result_domains = []
        headers = {
            'User-Agent': 'python-keystoneclient',
            'Accept': 'application/json',
            'X-Auth-Token': token_id
        }
        res = self.do_request("GET", "%s/domains" % endpoint,
                              headers=headers)
        domains = jsonutils.loads(res.read()).get('domains', [])
        if domains:
            for domain in domains:
                domain_id = domain.get('id', '')
                domain_config_res = \
                    self.do_request("GET",
                                    "%s/domains/%s" % (endpoint, domain_id),
                                    headers=headers)
                domain_config = jsonutils.loads(domain_config_res.read())
                if (hasattr(domain_config.get('config', {}), 'identity') and
                        hasattr(domain_config['config']['identity'], 'driver')
                        and domain_config['config']['identity']['driver'] ==
                        'ldap'):
                    continue
                result_domains.append(domain)
        return result_domains

    def get_users(self, token_id, endpoint, domain_id):
        users_result = []
        headers = {
            'User-Agent': 'python-keystoneclient',
            'Accept': 'application/json',
            'X-Auth-Token': token_id
        }
        res = self.do_request("GET", "%s/users" % endpoint,
                              headers=headers, params={'domain_id': domain_id})
        users = jsonutils.loads(res.read()).get('users', [])
        if users:
            for user in users:
                has_mapped = True
                user_options = user.get('options', {})
                if user_options.get('multi_factor_auth_enabled'):
                    multi_factor_auth_rules = user_options.get(
                        'multi_factor_auth_rules', [])
                    if multi_factor_auth_rules:
                        for factor_auth_rules in multi_factor_auth_rules:
                            if 'mapped' not in factor_auth_rules:
                                has_mapped = False
                            else:
                                has_mapped = True
                                break
                if has_mapped:
                    users_result.append(user)
        return users_result

    def get_groups(self, token_id, endpoint, domain_id):
        headers = {
            'User-Agent': 'python-keystoneclient',
            'Accept': 'application/json',
            'X-Auth-Token': token_id
        }
        res = self.do_request("GET", "%s/groups" % endpoint,
                              headers=headers, params={'domain_id': domain_id})
        return jsonutils.loads(res.read())

    def get_idp(self, token_id, endpoint, idp_id):
        headers = {
            'User-Agent': 'python-keystoneclient',
            'Accept': 'application/json',
            'Content-Type': 'application/json',
            'X-Auth-Token': token_id
        }
        res = self.do_request("GET", "%s/OS-FEDERATION/identity_providers/%s"
                              % (endpoint, idp_id), headers=headers)
        return jsonutils.loads(res.read())

    def add_idp(self, token_id, endpoint, idp_id, encrypt_data, cipher_id):
        headers = {
            'User-Agent': 'python-keystoneclient',
            'Accept': 'application/json',
            'Content-Type': 'application/json',
            'X-Auth-Token': token_id
        }
        body = {
            "content": encrypt_data,
            "cipher": {
                "req_encrypt": True,
                "id": cipher_id
            }
        }
        res = self.do_request("PUT",
                              "%s/OS-FEDERATION/identity_providers/%s"
                              % (endpoint, idp_id),
                              body=jsonutils.dumps(body), headers=headers)
        return jsonutils.loads(res.read())

    def update_idp(self, token_id, endpoint, idp_id, encrypt_data, cipher_id):
        headers = {
            'User-Agent': 'python-keystoneclient',
            'Accept': 'application/json',
            'Content-Type': 'application/json',
            'X-Auth-Token': token_id
        }
        body = {
            "content": encrypt_data,
            "cipher": {
                "req_encrypt": True,
                "id": cipher_id
            }
        }
        res = self.do_request("PATCH",
                              "%s/OS-FEDERATION/identity_providers/%s"
                              % (endpoint, idp_id),
                              headers=headers, body=jsonutils.dumps(body))
        return jsonutils.loads(res.read())

    def delete_idp(self, token_id, endpoint, idp_uuid):
        headers = {
            'User-Agent': 'python-keystoneclient',
            'Accept': 'application/json',
            'X-Auth-Token': token_id
        }
        self.do_request(
            "DELETE", "%s/OS-FEDERATION/identity_providers/%s"
            % (endpoint, idp_uuid), headers=headers)

    def get_idp_metadatas(self, token_id, endpoint):
        headers = {
            'User-Agent': 'python-keystoneclient',
            'Accept': 'application/json',
            'Content-Type': 'application/json',
            'X-Auth-Token': token_id
        }
        res = (self.do_request("GET", "%s/OS-FEDERATION/metadatas" % endpoint,
                               headers=headers))
        return jsonutils.loads(res.read())

    def get_idp_metadata(self, token_id, endpoint, metadata_id):
        headers = {
            'User-Agent': 'python-keystoneclient',
            'Accept': 'application/json',
            'Content-Type': 'application/json',
            'X-Auth-Token': token_id
        }
        res = (self.do_request(
            "GET", "%s/OS-FEDERATION/metadatas/%s" % (endpoint, metadata_id),
            headers=headers))
        return jsonutils.loads(res.read())

    def add_idp_metadata(self, token_id, endpoint, idp_metadata_uri):
        headers = {
            'User-Agent': 'python-keystoneclient',
            'Accept': 'application/json',
            'Content-Type': 'application/json',
            'X-Auth-Token': token_id
        }
        body = {
            'metadata': {'url': idp_metadata_uri}
        }
        res = (
            self.do_request("PUT", "%s/OS-FEDERATION/metadatas" % endpoint,
                            headers=headers, body=jsonutils.dumps(body)))
        metadata = jsonutils.loads(res.read()).get("metadata", {})
        return metadata.get("id", "")

    def update_idp_metadata(self, token_id, endpoint, metadata_id,
                            idp_metadata_uri):
        headers = {
            'User-Agent': 'python-keystoneclient',
            'Accept': 'application/json',
            'Content-Type': 'application/json',
            'X-Auth-Token': token_id
        }
        body = {
            'metadata': {'url': idp_metadata_uri}
        }
        res = (self.do_request("PATCH", "%s/OS-FEDERATION/metadatas/%s"
                               % (endpoint, metadata_id),
                               headers=headers,
                               body=jsonutils.dumps(body)))
        return jsonutils.loads(res.read())

    def delete_idp_metadata(self, token_id, endpoint, metadata_id):
        headers = {
            'User-Agent': 'python-keystoneclient',
            'Accept': 'application/json',
            'X-Auth-Token': token_id
        }
        (self.do_request("DELETE", "%s/OS-FEDERATION/metadatas/%s"
         % (endpoint, metadata_id), headers=headers))

    def add_mapping(self, token_id, endpoint, mapping):
        headers = {
            'User-Agent': 'python-keystoneclient',
            'Accept': 'application/json',
            'Content-Type': 'application/json',
            'X-Auth-Token': token_id
        }
        uuid_str = str(uuid.uuid4().hex)
        res = (self.do_request("PUT", "%s/OS-FEDERATION/mappings/%s"
                               % (endpoint, uuid_str),
                               headers=headers, body=jsonutils.dumps(mapping)))
        return jsonutils.loads(res.read())

    def update_mapping(self, token_id, endpoint, mapping_uuid, mapping):
        headers = {
            'User-Agent': 'python-keystoneclient',
            'Accept': 'application/json',
            'Content-Type': 'application/json',
            'X-Auth-Token': token_id
        }
        res = (self.do_request("PATCH", "%s/OS-FEDERATION/mappings/%s"
                               % (endpoint, mapping_uuid),
                               headers=headers,
                               body=jsonutils.dumps(mapping)))
        return jsonutils.loads(res.read())

    def delete_mapping(self, token_id, endpoint, mapping_uuid):
        headers = {
            'User-Agent': 'python-keystoneclient',
            'Accept': 'application/json',
            'X-Auth-Token': token_id
        }
        (self.do_request("DELETE", "%s/OS-FEDERATION/mappings/%s"
         % (endpoint, mapping_uuid), headers=headers))

    def get_mappings(self, token_id, endpoint):
        headers = {
            'User-Agent': 'python-keystoneclient',
            'Accept': 'application/json',
            'X-Auth-Token': token_id
        }
        res = self.do_request("GET", "%s/OS-FEDERATION/mappings" % endpoint,
                              headers=headers)
        return jsonutils.loads(res.read())

    def get_mapping(self, token_id, endpoint, mapping_uuid):
        headers = {
            'User-Agent': 'python-keystoneclient',
            'Accept': 'application/json',
            'X-Auth-Token': token_id
        }
        res = (self.do_request("GET", "%s/OS-FEDERATION/mappings/%s"
                               % (endpoint, mapping_uuid), headers=headers))
        return jsonutils.loads(res.read())

    def add_protocol_mapping(self, token_id, endpoint, idp_uuid, mapping_uuid,
                             idp_type):
        headers = {
            'User-Agent': 'python-keystoneclient',
            'Accept': 'application/json',
            'Content-Type': 'application/json',
            'X-Auth-Token': token_id
        }
        str(uuid.uuid4().hex)
        res = self.do_request(
            "PUT",
            "%s/OS-FEDERATION/identity_providers/%s/protocols/%s"
            % (endpoint, idp_uuid, idp_type),
            headers=headers,
            body=jsonutils.dumps({"protocol":
                                  {"mapping_id": mapping_uuid}}))
        return jsonutils.loads(res.read())

    def set_or_update_message_sender_config(self, token_id, endpoint,
                                            encrypt_data, cipher_id):
        headers = {
            'User-Agent': 'python-keystoneclient',
            'Accept': 'application/json',
            'Content-Type': 'application/json',
            'X-Auth-Token': token_id
        }
        body = {
            "content": encrypt_data,
            "cipher": {
                "req_encrypt": True,
                "id": cipher_id
            }
        }
        self.do_request("PATCH", "%s/domains/default/config" % endpoint,
                        headers=headers, body=jsonutils.dumps(body))

    def get_message_sender_config(self, token_id, endpoint):
        headers = {
            'User-Agent': 'python-keystoneclient',
            'Accept': 'application/json',
            'Content-Type': 'application/json',
            'X-Auth-Token': token_id
        }
        res = self.do_request("GET",
                              "%s/domains/default/config/sms" % endpoint,
                              headers=headers,
                              params={'include_default': True})
        return jsonutils.loads(res.read())

    def delete_message_sender_config(self, token_id, endpoint):
        headers = {
            'User-Agent': 'python-keystoneclient',
            'Accept': 'application/json',
            'Content-Type': 'application/json',
            'X-Auth-Token': token_id
        }
        self.do_request(
            "DELETE", "%s/domains/default/config/sms" % endpoint,
            headers=headers)

    def get_token_info_tecs_component(self, component_type: str, password: str = "",
                                      username: str = "daisy", project: str = "services",
                                      component_name: str = '', interface: str = 'internal') -> dict:
        decode_pwd = password if password else aes.aes_decrypt(CONF.password)
        try:
            tokens = self.get_keystone_token(
                password=decode_pwd, username=username, project=project)
        except Exception as e:
            msg = 'get token failed.%s' % e
            LOG.error(msg)
            raise Exception(msg)
        token_id = tokens[1]
        expires_at = tokens[0].get('token', {}).get('expires_at')
        catalogs = tokens[0].get('token', {}).get('catalog', [])
        if not catalogs:
            LOG.info("the token is %s" % tokens[0].get('token', {}))
            msg = 'the catalog of token is empty.'
            LOG.error(msg)
            raise Exception(msg)
        url = ''
        for catalog in catalogs:
            if catalog.get('type') != component_type:
                continue
            if component_name and catalog.get('name') != component_name:
                continue
            endpoints = catalog.get('endpoints', [])
            for endpoint in endpoints:
                if endpoint.get('interface') != interface:
                    continue
                url = endpoint.get('url', '')
                break
            break
        if not url:
            LOG.info("the catalogs is %s" % catalogs)
            msg = 'the internal url is empty.'
            LOG.error(msg)
            raise Exception(msg)
        host_info = url.split('/')[2]
        ip = host_info[:host_info.rindex(':')].strip('[').strip(']')
        port_str = host_info[host_info.rindex(':') + 1:]
        port = int(port_str) if port_str.isdigit() else None

        api_version_path = ""
        if len(url.split('/')) > 3:
            api_version_path = '/' + url.split('/')[3]

        try:
            tenant_id = '/' + url.split('/')[3] + '/' + url.split('/')[4]
        except Exception:
            tenant_id = ""
        return {
            "token_id": token_id,
            "ip": ip,
            "port": port,
            "token_expired_at": expires_at,
            "tenant_id": tenant_id,
            "api_version_path": api_version_path
        }

    def project_list(self, token_id, params=None):
        headers = {
            'User-Agent': 'python-keystoneclient',
            'Accept': 'application/json',
            'X-Auth-Token': token_id
        }
        url = "/v3/projects"
        res = self.do_request("GET", url, headers=headers, params=params)
        return jsonutils.loads(res.read())

    def get_admin_tenant_id(self, token_id):
        projects = self.project_list(token_id)
        projects = projects.get("projects", [])
        projects = [project for project in projects
                    if project["enabled"] and project["name"] == 'admin']
        return projects[0]["id"] if projects else ''

    def role_list(self, token_id, params=None):
        headers = {
            'User-Agent': 'python-keystoneclient',
            'Accept': 'application/json',
            'X-Auth-Token': token_id
        }
        url = "/v3/roles"
        res = self.do_request("GET", url, headers=headers, params=params)
        return jsonutils.loads(res.read())

    def get_role_id(self, token_id, name):
        roles = self.role_list(token_id)
        roles = roles.get("roles", [])
        roles = [role for role in roles
                 if role["name"] == name]
        return roles[0]["id"] if roles else ''

    def user_add(self, token_id, meta):
        headers = {
            'User-Agent': 'python-keystoneclient',
            'Accept': 'application/json',
            'X-Auth-Token': token_id
        }
        body = {
            "user": {
                "default_project_id": meta.get('project_id'),
                "domain_id": "default",
                "name": meta.get('name'),
                "password": meta.get('password'),
                "description": meta.get('description', ''),
                "tecs_component_user": meta.get('tecs_component_user', False),
                "options": {
                    "ignore_password_expiry": meta.get('options', {}).
                    get('ignore_password_expiry', True),
                    "ignore_disable_user_account_days_inactive": meta.get(
                        'options', {}).
                    get('ignore_disable_user_account_days_inactive', False)
                }
            }
        }
        url = "/v3/users"
        res = self.do_request(
            "POST", url, headers=headers, body=jsonutils.dumps(body))
        return jsonutils.loads(res.read())

    def assign_role_to_user_on_project(self, token_id, meta):
        headers = {
            'User-Agent': 'python-keystoneclient',
            'Accept': 'application/json',
            'X-Auth-Token': token_id
        }
        url = "/v3/projects/{project_id}/users/{user_id}/roles/" \
              "{role_id}".format(**meta)
        res = self.do_request("PUT", url, headers=headers)
        return res.read()

    def reset_user_password(self, token_id, user_id, new_pwd):
        headers = {
            'User-Agent': 'python-keystoneclient',
            'Accept': 'application/json',
            'X-Auth-Token': token_id
        }
        url = "/v3/users/%s" % user_id
        body = {"user": {
            "password": new_pwd
        }}
        res = self.do_request("PATCH", url, headers=headers,
                              body=jsonutils.dumps(body))
        return res.read()

    def get_user_permissions(self, auth_token_id, subject_token_id):
        headers = {
            'User-Agent': 'python-client',
            'content-type': 'application/json',
            'Accept': 'application/json',
            'X-Auth-Token': auth_token_id,
            'X-Subject-Token': subject_token_id
        }
        url = "/v3/auth/tokens"
        res = self.do_request("GET", url, headers=headers)
        return jsonutils.loads(res.read())


class KeystoneClientV2(KeystoneClient):
    def __init__(self, component_type='identity', username=None,
                 password=None, project=None, use_ssl=True):
        self.component_type = component_type
        self.username = username if username else "daisy"
        self.password = \
            password if password else aes.aes_decrypt(CONF.password)

        req = webob.Request.blank('/')
        req.context = RequestContext(is_admin=True,
                                     user='fake user',
                                     project_id='fake tenant')
        self.keystone_config = common.get_keystone_config(req)
        self.keystone_host = self.keystone_config["keystone_host"]
        self.keystone_use_ssl = self.keystone_config["use_ssl"]
        self.daisy_project = self.keystone_config["project"]
        self.project = project if project else self.daisy_project

        keystoneclient = KeystoneClient(host=self.keystone_host,
                                        use_ssl=self.keystone_use_ssl)
        self.keystone_info = keystoneclient.get_token_info_tecs_component(
            self.component_type, self.password, self.username, self.project)

        ip = self.keystone_info["ip"]
        port = self.keystone_info["port"]
        super(KeystoneClientV2, self).__init__(ip, port,
                                               use_ssl=self.keystone_use_ssl)

    def get_token_id(self):
        return self.keystone_info["token_id"]

    def get_api_version_path(self):
        return self.keystone_info["api_version_path"]


class TecsEnhanceClient(TecsClient):
    def __init__(self, component_type,
                 password=None, username=None, project=None,
                 use_ssl=True):
        self.db_api = calla.db.get_api()
        self.component_type = component_type
        self.password = \
            password if password else aes.aes_decrypt(CONF.password)
        self.username = username if username else "daisy"
        self.keystone_config = self.get_internal_vip()
        self.keystone_host = self.keystone_config["keystone_host"]
        self.keystone_use_ssl = self.keystone_config["use_ssl"]
        self.daisy_project = self.keystone_config["project"]
        self.project = project if project else self.daisy_project
        self.tenant_id = ""
        self.keystoneclient = KeystoneClient(host=self.keystone_host,
                                             use_ssl=self.keystone_use_ssl)
        keystone_info = self.keystoneclient.get_token_info_tecs_component(
            self.component_type, self.password, self.username, self.project)
        self.host = keystone_info['ip']
        self.port = keystone_info['port']
        self.token_id = keystone_info['token_id']
        self.token_expired_at = keystone_info['token_expired_at']
        self.tenant_id = keystone_info['tenant_id']
        self.api_version_path = keystone_info.get("api_version_path")
        TecsClient.__init__(self, self.host, self.port,
                            configure_via_auth=False,
                            key_file=self.key_file,
                            cert_file=self.cert_file,
                            use_ssl=use_ssl, insecure=True)

    def get_internal_vip(self):
        """
        :return: keystone config
        keystone_config = {'keystone_host': 'internal-vip',
                       'use_ssl': True,
                       'project': 'services'}
        """
        req = webob.Request.blank('/')
        req.context = RequestContext(is_admin=True,
                                     user='fake user',
                                     project_id='fake tenant')
        return common.get_keystone_config(req)

    @staticmethod
    def refresh_token(func):
        def wrapper(self, *args, **kwargs):
            expires_time = timeutils.normalize_time(
                timeutils.parse_isotime(self.token_expired_at))
            cur_time = timeutils.utcnow()
            run_time = timeutils.datetime.timedelta(seconds=EXPIRES_AHEAD)
            if (cur_time + run_time) >= expires_time:
                tokens = \
                    self.keystoneclient.get_keystone_token(
                        self.password, self.username, self.project)
                self.token_id = tokens[1]
                self.token_expired_at = tokens[0].get('token', {}).get(
                    'expires_at')
            return func(self, *args, **kwargs)

        return wrapper

    def readFileAsContent(self, file_path):
        try:
            with open(file_path, 'rb') as f:
                filecontent = f.read()
        except Exception as e:
            raise RuntimeError(
                "The Error Message in readFileAsContent() : {0}".format(e))
        return filecontent

    def get_content_type(self, filename):
        import mimetypes
        return mimetypes.guess_type(filename)[0] or 'application/octet-stream'

    def encode_multipart_formdata_for_excel(self, fields):
        if six.PY2:
            return self.encode_multipart_formdata_for_excel_py2(fields)
        else:
            return self.encode_multipart_formdata_for_excel_py3(fields)

    def encode_multipart_formdata_for_excel_py2(self, fields):
        reg = "0123456789abcdefghigklmnopqrstuvwxyz" \
              "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        boundary = '----WebKitFormBoundary%s' % \
                   ''.join(random.sample(reg, 16))
        body = []
        for key in fields:
            value = fields[key]
            if key in ["excel_file"]:
                body.append('--%s\r\n' % boundary)
                file_name = value.split("/")[-1]
                body.append('Content-Disposition: form-data; name="%s"; '
                            'filename="%s"\r\n' % (key, file_name))
                body.append(
                    'Content-Type:%s\r\n' % self.get_content_type(file_name))
                body.append('\r\n')
                body.append(self.readFileAsContent(value) + "\r\n")
        body.append('\r\n--' + boundary + '--\r\n')
        body.append('\r\n')
        # body = "".join(line)
        content_type = 'multipart/form-data; boundary=%s' % boundary
        return content_type, body

    def encode_multipart_formdata_for_excel_py3(self, fields):
        reg = "0123456789abcdefghigklmnopqrstuvwxyz" \
              "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        boundary = convert_str_to_bytes("----WebKitFormBoundary%s" %
                                        ''.join(random.sample(reg, 16)))
        body = []

        for key in fields:
            value = fields[key]
            if key in ["excel_file"]:
                body.append(b'--' + boundary + b'\r\n')
                file_name = value.split("/")[-1]
                scontent = 'Content-Disposition: form-data; name="%s"; ' \
                           'filename="%s"\r\n' % (key, file_name)
                body.append(convert_str_to_bytes(scontent))
                body.append(convert_str_to_bytes(
                    'Content-Type:%s\r\n' %
                    self.get_content_type(file_name)))
                body.append(b'\r\n')
                body.append(self.readFileAsContent(value) + b'\r\n')
        body.append(b'\r\n--' + boundary + b'--\r\n')
        body.append(b'\r\n')
        # body = "".join(line)
        content_type = convert_bytes_to_str(
            b'multipart/form-data; boundary=' + boundary)
        return content_type, body


class NovaClient(TecsClient):
    """A client for the Registry image metadata service."""

    DEFAULT_PORT = 5000

    def __init__(self, host=None, port=None,
                 identity_headers=None, global_request_id='', **kwargs):
        """
        """
        # NOTE (dprince): by default base client overwrites host and port
        # settings when using keystone. configure_via_auth=False disables
        # this behaviour to ensure we still send requests to the Registry API
        self.identity_headers = identity_headers
        self.global_request_id = global_request_id
        TecsClient.__init__(self, host, port,
                            configure_via_auth=False,
                            key_file=self.key_file,
                            cert_file=self.cert_file,
                            use_ssl=True, insecure=True,
                            global_request_id=self.global_request_id,
                            **kwargs)

    def get_nova_services(self, token_id, endpoint):
        headers = {
            'User-Agent': 'python-novaclient',
            'Accept': 'application/json',
            'X-OpenStack-Nova-API-Version': '2.25',
            'X-Auth-Token': token_id
        }
        res = self.do_request("GET", "%s/os-services" % endpoint,
                              headers=headers)
        return jsonutils.loads(res.read())

    def delete_nova_service(self, token_id, endpoint, service_id):
        headers = {
            'User-Agent': 'python-novaclient',
            'Accept': 'application/json',
            'X-OpenStack-Nova-API-Version': '2.25',
            'X-Auth-Token': token_id
        }
        res = self.do_request(
            "DELETE", "%s/os-services/%s" % (endpoint, service_id),
            headers=headers)
        return res

    def check_host_with_nova(self, token_id, endpoint, host_name):
        headers = {
            'User-Agent': 'python-novaclient',
            'Accept': 'application/json',
            'X-OpenStack-Nova-API-Version': '2.25',
            'X-Auth-Token': token_id
        }
        try:
            res = self.do_request(
                "GET", "%s/os-hypervisors/%s/servers" % (
                    endpoint, host_name),
                headers=headers)
            return jsonutils.loads(res.read())
        except exception.NotFound:
            msg = "not open openstack-nova-compute.service"
            LOG.warn(msg)
            return {}
        except Exception as e:
            msg = '%s' % e
            LOG.error(msg)
            raise Exception(msg)

    def get_nova_hypervisor_servers(self, token_id, endpoint, hostname=None):  # noqa
        """"
        hypervisor-servers like:
        {
            "hypervisors": [
                {
                    "id": "1ef29918-6aab-4f9e-ba90-274c82ef49a1",
                    "hypervisor_hostname": "xxxxxx1",
                    "state": "up",
                    "status": "enabled",
                    "servers": [
                        {
                            "name": "instance-00000248",
                            "uuid": "xxxb"
                        }
                    ]
                }
            ]
        }
        """
        headers = {
            'User-Agent': 'python-novaclient',
            'Accept': 'application/json',
            'X-OpenStack-Nova-API-Version': '2.79',
            'X-Auth-Token': token_id
        }
        try:
            params = {'with_servers': 'True'}
            if hostname:
                params['hypervisor_hostname_pattern'] = hostname
            res = self.do_request("GET", "{}/os-hypervisors".format(
                endpoint), headers=headers, params=params)
            return jsonutils.loads(res.read())
        except exception.NotFound:
            msg = "not open openstack-nova-compute.service"
            LOG.warn(msg)
            return {}
        except Exception as e:
            msg = '%s' % e
            LOG.error(msg)
            raise Exception(msg)

    def get_nova_hypervisor_show(self, token_id, endpoint, hostname):
        headers = {
            'User-Agent': 'python-novaclient',
            'Accept': 'application/json',
            'X-OpenStack-Nova-API-Version': '2.79',
            'X-Auth-Token': token_id
        }
        try:
            res = self.do_request("GET", "{}/os-hypervisors/{}".format(
                endpoint, hostname), headers=headers)
            return jsonutils.loads(res.read())
        except exception.NotFound:
            msg = "not open openstack-nova-compute.service"
            LOG.warn(msg)
            return {}
        except Exception as e:
            msg = '%s' % e
            LOG.error(msg)
            raise Exception(msg)

    def get_nova_az(self, token_id, endpoint):
        headers = {
            'User-Agent': 'python-novaclient',
            'Accept': 'application/json',
            'X-OpenStack-Nova-API-Version': '2.25',
            'X-Auth-Token': token_id
        }
        res = self.do_request(
            "GET", "%s/os-availability-zone/detail" % endpoint,
            headers=headers)
        return jsonutils.loads(res.read())

    def get_nova_aggregate(self, token_id, endpoint):
        headers = {
            'User-Agent': 'python-novaclient',
            'Accept': 'application/json',
            'X-OpenStack-Nova-API-Version': '2.25',
            'X-Auth-Token': token_id
        }
        res = self.do_request(
            "GET", "%s/os-aggregates" % endpoint,
            headers=headers)
        return jsonutils.loads(res.read())

    """
    def neo_node_bmc_reboot(self, token_id, endpoint, host_name):
        headers = {
            'User-Agent': 'python-novaclient',
            'Accept': 'application/json',
            'X-OpenStack-Nova-API-Version': '2.25',
            'X-Auth-Token': token_id
        }
        res = self.do_request(
            "POST", "%s/neo-node-bmc-reboot" % endpoint,
            body=jsonutils.dumps(host_name),
            headers=headers)
        return jsonutils.loads(res.read())
    """


class CephClient(BaseClient):
    """A client for the Ceph metadata service."""

    DEFAULT_PORT = 8100

    def __init__(self, host=None, port=DEFAULT_PORT,
                 token_id=None, session_id=None,
                 identity_headers=None, access_version="v2",
                 global_request_id='', **kwargs):
        """
        """
        # NOTE (dprince): by default base client overwrites host and port
        # settings when using keystone. configure_via_auth=False disables
        # this behaviour to ensure we still send requests to the Registry API
        self.identity_headers = identity_headers
        self._host = host
        self._token_id = token_id
        self.global_request_id = global_request_id
        self._session_id = session_id
        self.access_version = access_version
        self._headers = {
            'User-Agent': 'python-cephclient',
            'Accept': 'application/json',
            'Content-Type': 'application/json',
            'Referer': ('https://[%s]:%d/content/index.html'
                        % (self._host, port)),
            'X-XSRF-TOKEN': self._token_id,
            'X-OPENSTACK-REQUEST-ID': self.global_request_id,
            'Cookie': 'XSRF-TOKEN=%s; calamari_sessionid=%s' %
                      (self._token_id, self._session_id)
        }
        self.ca_file_flag = False
        if port == "":
            port = CephClient.DEFAULT_PORT
        ca_file, cert_file, key_file = common.get_ceph_certificate(host)
        ca_file = ca_file if ca_file else None
        if ca_file:
            self.ca_file_flag = True
        cert_file = cert_file if cert_file else None
        key_file = key_file if key_file else None
        if ca_file:
            insecure = False
        else:
            insecure = True
        BaseClient.__init__(self, host, port,
                            configure_via_auth=False,
                            use_ssl=True, insecure=insecure, key_file=key_file,
                            cert_file=cert_file, ca_file=ca_file, **kwargs)

    def check_crl(self, crl_file):
        '''Check whether the server certificate is revoked'''
        try:
            ctx = ssl.create_default_context(cafile=self.ca_file)
            ctx.verify_flags = ssl.VERIFY_CRL_CHECK_LEAF
            ctx.load_verify_locations(cafile=crl_file)
            sock = ctx.wrap_socket(socket.socket(), server_hostname=self._host)
            sock.connect((self._host, self.port))
            sock.getpeercert()
        except ssl.SSLError as e:
            if 'CERTIFICATE_VERIFY_FAILED' in e.strerror:
                msg = 'Certificate verify failed: %s' % e.strerror
                raise Exception(msg)

    def do_request(self, method, action, **kwargs):
        try:
            kwargs['headers'] = kwargs.get('headers', {})
            kwargs['headers'].update(self.identity_headers or {})
            kwargs['headers'].update(
                {'X-OPENSTACK-REQUEST-ID': self.global_request_id})
            crl_file = common.get_ceph_crl_file(self._host)
            if crl_file and self.ca_file_flag:
                self.check_crl(crl_file)
            res = super(CephClient, self).do_request(method,
                                                     action,
                                                     **kwargs)
            status = res.status
            request_id = res.getheader('x-openstack-request-id')
            msg = ("Ceph request %(method)s %(action)s HTTP %(status)s"
                   " request id %(request_id)s" %
                   {'method': method, 'action': action,
                    'status': status, 'request_id': request_id})
            LOG.debug(msg)

        except Exception as exc:
            with excutils.save_and_reraise_exception():
                exc_name = exc.__class__.__name__
                LOG.exception(_LE("Ceph client request %(method)s "
                                  "%(action)s raised %(exc_name)s"),
                              {'method': method, 'action': action,
                               'exc_name': exc_name})
        return res

    def login(self, username, password):
        """
        Login CEPH Manage Node
        """
        headers = {
            'Content-Type': 'application/json',
        }
        body = {"Username": username, "Password": password}
        res = self.do_request("POST", "/api/v1/auth/login",
                              body=jsonutils.dumps(body),
                              headers=headers)
        header = res.getheaders()
        cookie = dict(header).get('set-cookie', '')
        if cookie == '':
            cookie = dict(header)['Set-Cookie']
        calamari_session_id = cookie.split(";")[0]
        session = calamari_session_id.split("=")[1]
        data = jsonutils.loads(res.read())
        token = data.get('Token', '')
        data.pop('Token', None)
        LOG.info("login result %s", data)
        return {"token": token, "session": session}

    def get_clusters(self):
        if self.access_version == 'v3':
            url = "/api/v3/clusters"
        else:
            url = "/api/v2/user/me/clusters"
        res = self.do_request("GET", url, headers=self._headers)
        LOG.info('res %s' % res)
        rets = json.loads(res.read())
        for ret in rets:
            if 'fsid' not in ret:
                continue
            ret['cluster_id'] = ret['fsid']
        return rets

    def create_ceph_device(self, cluster_id, device_info):
        """
        Create a ceph device
        """
        LOG.info("create_ceph_device access version: %s" % self.access_version)
        res = self.do_request("POST",
                              "/api/v2/cluster/%s/tecs" % cluster_id,
                              body=jsonutils.dumps(device_info),
                              headers=self._headers)
        # Registry returns a JSONified dict(image=image_info)
        return_val = res.read()
        if not return_val:
            return {}
        data = jsonutils.loads(return_val)
        return data

    def delete_ceph_device(self, cluster_id, nick_name):
        """
        Delete a ceph device
        """
        body = {}
        res = self.do_request(
            "DELETE",
            "/api/v2/cluster/%s/tecs/%s" % (cluster_id, nick_name),
            body=jsonutils.dumps(body),
            headers=self._headers)
        # Registry returns a JSONified dict(image=image_info)
        return_val = res.read()
        if not return_val:
            return {}
        data = jsonutils.loads(return_val)
        return data

    def install(self, cluster_id, nick_name, hosts_info):
        """
        install ceph client
        """
        res = self.do_request("POST", "/api/v2/cluster/%s/tecs/%s/hosts" %
                              (cluster_id, nick_name),
                              body=jsonutils.dumps(hosts_info),
                              headers=self._headers)
        # Registry returns a JSONified dict(image=image_info)
        return_val = res.read()
        if not return_val:
            return {}
        data = jsonutils.loads(return_val)
        return data

    def get_install_progress(self, cluster_id, nick_name):
        res = self.do_request(
            "GET",
            "/api/v2/cluster/%s/tecs/%s/hosts/progress" % (cluster_id,
                                                           nick_name),
            headers=self._headers)
        return_val = res.read()
        if not return_val:
            return {}
        data = jsonutils.loads(return_val)
        return data

    def set_storage_pools(self, cluster_id, nick_name, pool_info):
        """
        Bind the storage pools that the client backend "nick_name" can access,
        and specify the users who can access these storage pools.
        params:
            cluster_id: ceph fsid
            nick_name: storage device name
            pool_info:
                {"name": user, "pools": pools}
        Asynchronous interface. Needs to query the progress.
        """
        res = self.do_request("PATCH", "/api/v2/cluster/%s/tecs/%s/pools" %
                              (cluster_id, nick_name),
                              body=jsonutils.dumps(pool_info),
                              headers=self._headers)
        # Registry returns a JSONified dict(image=image_info)
        return_val = res.read()
        if not return_val:
            return {}
        data = jsonutils.loads(return_val)
        return data

    def get_storage_pools_progress(self, cluster_id, nick_name):
        res = self.do_request(
            "GET",
            "/api/v2/cluster/%s/tecs/%s/pools/progress" % (cluster_id,
                                                           nick_name),
            headers=self._headers)
        return_val = res.read()
        if not return_val:
            return {}
        data = jsonutils.loads(return_val)
        return data

    def create_glance_user(self, cluster_id, nick_name, glance_user):
        """
        Create glance user
        """
        LOG.info("common create_glance_user: %s-%s-%s", cluster_id, nick_name,
                 glance_user)
        res = self.do_request("PATCH",
                              "/api/v2/cluster/%s/tecs" % cluster_id,
                              body=jsonutils.dumps({
                                  'nick_name': nick_name,
                                  'glance_user': glance_user
                              }),
                              headers=self._headers)
        # Registry returns a JSONified dict(image=image_info)
        return_val = res.read()
        if not return_val:
            return {}
        data = jsonutils.loads(return_val)
        return data

    def get_content_type(self, filename):
        import mimetypes
        return mimetypes.guess_type(filename)[0] or 'application/octet-stream'

    def encode_multipart_formdata_for_excel(self, fields):
        if six.PY2:
            return self.encode_multipart_formdata_for_excel_py2(fields)
        else:
            return self.encode_multipart_formdata_for_excel_py3(fields)

    def encode_multipart_formdata_for_excel_py2(self, fields):
        reg = "0123456789abcdefghigklmnopqrstuvwxyz" \
              "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        boundary = '----WebKitFormBoundary%s' % \
                   ''.join(random.sample(reg, 16))
        body = []
        for key in fields:
            value = fields[key]
            if key in ["excel_file"]:
                body.append('--%s\r\n' % boundary)
                file_name = value.split("/")[-1]
                body.append('Content-Disposition: form-data; name="%s"; '
                            'filename="%s"\r\n' % (key, file_name))
                body.append(
                    'Content-Type:%s\r\n' % self.get_content_type(file_name))
                body.append('\r\n')
                body.append(self.readFileAsContent(value) + "\r\n")
        body.append('\r\n--' + boundary + '--\r\n')
        body.append('\r\n')
        # body = "".join(line)
        content_type = 'multipart/form-data; boundary=%s' % boundary
        return content_type, body

    def encode_multipart_formdata_for_excel_py3(self, fields):
        reg = "0123456789abcdefghigklmnopqrstuvwxyz" \
              "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        boundary = convert_str_to_bytes("----WebKitFormBoundary%s" %
                                        ''.join(random.sample(reg, 16)))
        body = []
        for key in fields:
            value = fields[key]
            if key in ["excel_file"]:
                body.append(b'--' + boundary + b'\r\n')
                file_name = value.split("/")[-1]
                scontent = 'Content-Disposition: form-data; name="%s"; ' \
                           'filename="%s"\r\n' % (key, file_name)
                body.append(convert_str_to_bytes(scontent))
                body.append(convert_str_to_bytes(
                    'Content-Type:%s\r\n' %
                    self.get_content_type(file_name)))
                body.append(b'\r\n')
                body.append(self.readFileAsContent(value) + b'\r\n')
        body.append(b'\r\n--' + boundary + b'--\r\n')
        body.append(b'\r\n')
        # body = "".join(line)
        content_type = convert_bytes_to_str(
            b'multipart/form-data; boundary=' + boundary)
        return content_type, body

    def encode_multipart_formdata(self, fields):
        reg = "0123456789abcdefghigklmnopqrstuvwxyz" \
              "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        boundary = '----WebKitFormBoundary%s' % \
                   ''.join(random.sample(reg, 16))
        crlf = '\r\n'
        line = []
        for key in fields:
            value = fields[key]
            if key in ["object_file", "key_file"]:
                line.append('--' + boundary)
                file_name = value.split("/")[-1]
                line.append('Content-Disposition: form-data; name="%s"; '
                            'filename="%s"' % (key, file_name))
                line.append('Content-Type:application/gzip')
                line.append('')
                if six.PY2:
                    line.append(self.readFileAsContent(value))
                else:
                    line.append(str(self.readFileAsContent(value),
                                    encoding="utf-8"))
            else:
                line.append('--' + boundary)
                line.append('Content-Disposition: form-data; name="%s"'
                            % key)
                line.append('')
                line.append(value)
        line.append('--' + boundary + '--')
        line.append('')
        body = crlf.join(line)
        content_type = 'multipart/form-data; boundary=%s' % boundary
        if six.PY2:
            return content_type, body
        else:
            return content_type, convert_str_to_bytes(body)

    def readFileAsContent(self, file_path):
        try:
            with open(file_path, 'rb') as f:
                filecontent = f.read()
        except Exception as e:
            raise RuntimeError(
                "The Error Message in readFileAsContent() : {0}".format(e))
        return filecontent

    def update_ceph_key(self, key_file, user, key_type, cluster_id, nick_name):
        (content_type, body) = self.encode_multipart_formdata(
            {
                'key_file': str(key_file),
                'key_type': str(key_type),
                'user': str(user)
            }
        )
        self._headers['Content-Type'] = content_type
        self._headers['Accept'] = '*/*'
        url = str("/api/v2/cluster/%s/tecs/%s/key" % (cluster_id, nick_name))
        res = self.do_request("PATCH",
                              url,
                              body=body,
                              headers=self._headers)
        return res.status

    def get_update_cpeh_key_progress(self, cluster_id, nick_name):
        res = self.do_request(
            "GET",
            "/api/v2/cluster/%s/tecs/%s/key/progress" %
            (cluster_id, nick_name),
            headers=self._headers)
        return json.loads(res.read())

    def get_access_version(self):
        """
        GET /api/access-version
        Return status:
            200: Normal status, return v3, use the decoupled interface.
            404: Non-existent url, return v2, use the original interface.
            others: Access to ceph is abnormal, raise error.
        """
        status_code = ""
        access_url = "/api/access-version"
        try:
            res = self.do_request(
                "GET",
                access_url,
                headers=self._headers)
            status_code = res.status
        except exception.NotFound:
            msg = "Non-existent access url %s. " \
                  "return status_code 404." % access_url
            LOG.warn(msg)
            status_code = 404
        except Exception as e:
            LOG.info("Failed to get access version, %s" % e)
        LOG.info("get access version status code: %s" % status_code)
        if status_code == 200:
            msg = "return v3, use the decoupled interface."
            LOG.info(msg)
            return "v3"
        elif status_code == 404:
            msg = "Non-existent access url %s, return v2, use the original" \
                  " interface." % access_url
            LOG.info(msg)
            return "v2"
        else:
            err_msg = "Access to ceph is abnormal, raise error."
            LOG.error(err_msg)
            raise Exception(err_msg)

    def register_app_on_ceph(self, fsid, nick_name):
        """
        For the ceph client application, it needs to register in the ceph
        cluster specified by fsid.
        POST /api/v3/clusters/<fsid>/apps
        Input:
            {
                "name": nick_name,
                "app_type": "OpenStack",
                "description": "Clove client TECS."
            }
        Return status:
            200: Normal status, register successfully.
            400: Abnormal status, register failed.
        Asynchronous interface. Needs to query the progress.
        """
        ceph_client_info = {
            "name": nick_name,
            "app_type": "OpenStack",
            "description": "Clove client TECS."
        }
        register_url = "/api/v3/clusters/%s/apps" % fsid
        LOG.info("register client info:%s" % ceph_client_info)
        try:
            res = self.do_request(
                "POST",
                register_url,
                body=jsonutils.dumps(ceph_client_info),
                headers=self._headers)
            return_val = res.read()
            if not return_val:
                return {}
            data = jsonutils.loads(return_val)
            return data
        except exception.Invalid as e:
            err_msg = utils.exception_to_str(e)
            if 'App already existed' in err_msg:
                LOG.info("%s" % err_msg)
                return {}
            else:
                LOG.error(err_msg)
                raise Exception(err_msg)
        except Exception as e:
            err_msg = "delete %s failed, %s" % (nick_name, e)
            LOG.error(err_msg)
            raise Exception(err_msg)

    def unregister_app_on_ceph(self, fsid, nick_name, force=False):
        """
        Delete the app record registered in ceph. If there is user under app,
        the record cannot be deleted and will return failure.
        Delete /api/v3/clusters/<fsid>/apps/<app_name>
        Delete /api/v3/clusters/<fsid>/apps/<app_name>?force
        Input: None
        Return status:
            200: Normal status, unregister successfully.
            400: Abnormal status, unregister failed.
        The deletion interface with the ?force parameter in url,
        which is an asynchronous interface, needs to query the progress.
        """
        unregister_url = "/api/v3/clusters/%s/apps/%s" % (fsid, nick_name)
        params = {}
        if force:
            params = {"force": True}
        LOG.info("delete ceph storage device %s" % nick_name)
        try:
            res = self.do_request("DELETE",
                                  unregister_url,
                                  headers=self._headers,
                                  params=params)
            return_val = res.read()
            if not return_val:
                return {}
            data = jsonutils.loads(return_val)
            if not isinstance(data, dict):
                return {"message": data}
            return data
        except exception.NotFound as e:
            LOG.info("APP not existed, %s" % e)
            return {}
        except Exception as e:
            err_msg = "delete %s failed, %s" % (nick_name, e)
            LOG.error(err_msg)
            raise Exception(err_msg)

    def add_ceph_client_access_user(self, fsid, nick_name, user_info):
        """
        Add users who can access the storage devices created for the ceph client.
        POST /api/v3/clusters/<fsid>/apps/<app_name>/cephx-users
        Input:
            users_info = {
                    "name": "glance",
                    "pools": "pool_1,pool_2" # optional
                }
        Output:
            {"request_id": "2437e4e1-3b27-4db1-b148-74d389e21c23"}
        Asynchronous interface. Needs to query the progress.
        """
        add_url = "/api/v3/clusters/%s/apps/%s/cephx-users" % (fsid, nick_name)
        LOG.info("add ceph users info:%s" % user_info)
        res = self.do_request("POST",
                              add_url,
                              body=jsonutils.dumps(user_info),
                              headers=self._headers)
        return_val = res.read()
        if not return_val:
            return {}
        data = jsonutils.loads(return_val)
        if not isinstance(data, dict):
            return {"message": data}
        return data

    def delete_ceph_client_access_user(self, fsid, nick_name, user_name):
        """
        Delete a user "user_name" who can access the storage devices created
        for the ceph client.
        Delete /api/v3/clusters/<fsid>/apps/<app_name>/cephx-users/<user_name>
        Input: None
        Output: {"request_id": "2437e4e1-3b27-4db1-b148-74d389e21c23"}
        Asynchronous interface. Needs to query the progress.
        """
        del_url = "/api/v3/clusters/%s/apps/%s/cephx-users/%s" % (
            fsid, nick_name, user_name)
        LOG.info("delete %s ceph user: %s" % (nick_name, user_name))
        try:
            # Admin users cannot be deleted.
            # Otherwise, the ceph cluster will break down.
            if user_name == 'admin':
                return {}
            res = self.do_request("DELETE", del_url, headers=self._headers)
            return_val = res.read()
            if not return_val:
                return {}
            data = jsonutils.loads(return_val)
            return data
        except exception.NotFound as e:
            LOG.info("No user existed, %s" % e)
            return {}
        except Exception as e:
            err_msg = "delete ceph user %s failed, %s" % (user_name, e)
            LOG.error(err_msg)
            raise Exception(err_msg)

    def set_storage_pools_access_user(self, fsid, nick_name, user_name, pools):
        """
        Sets storage pools access user through an update user interface.
        PATCH /api/v3/clusters/<fsid>/apps/<app_name>/cephx-users/<user_name>
        Input:
            info = {
                        "pools": "pool_1,pool_2" # optional
                    }
        Output: {"request_id": "2437e4e1-3b27-4db1-b148-74d389e21c23"}
        Asynchronous interface. Needs to query the progress.
        """
        update_url = "/api/v3/clusters/%s/apps/%s/cephx-users/%s" % (
            fsid, nick_name, user_name)
        LOG.info(
            "set %s access user %s for %s" % (pools, user_name, nick_name))
        res = self.do_request("PATCH",
                              update_url,
                              body=jsonutils.dumps({"pools": pools,
                                                    "operate": "add_pool"}),
                              headers=self._headers)
        return_val = res.read()
        if not return_val:
            return {}
        data = jsonutils.loads(return_val)
        return data

    def query_ceph_task_progress(self, request_id):
        """
        Query ceph task progress by request_id.
        GET /api/v3/requests/<request_id>.
        Input: None
        Output:
            {
                "state": "new|submitted|complete",
                "progress": 70,
                "error": True|False,
                "error_message": "",
                "headline": "Creating pool 'volumes' ",
                "status": "Completed successfully",
                "result": {
                    "/dev/vdc": {
                        "osd_id": "6",
                        "ret": 0
                    }
                }
            }
        """
        query_url = "/api/v3/requests/%s" % request_id
        res = self.do_request("GET",
                              query_url,
                              body=jsonutils.dumps({}),
                              headers=self._headers)
        return_val = res.read()
        if not return_val:
            return {}
        data = jsonutils.loads(return_val)
        return data

    def get_yum_repo_content(self, fsid):
        """
        Get yum repo content.
        GET /api/v3/clusters/<fsid>/client-yum-repo
        Return status:
            201: Normal status
        """
        get_yum_repo_url = "/api/v3/clusters/%s/client-yum-repo" % fsid
        res = self.do_request(
            "GET", get_yum_repo_url, headers=self._headers)
        return_val = res.read()
        if not return_val:
            return {}
        data = jsonutils.loads(return_val)
        return data

    def get_ceph_conf_content(self, fsid):
        """
        Get ceph client conf content.
        GET /api/v3/clusters/<fsid>/client-conf
        Return status:
            200: Normal status
        """
        get_ceph_conf_url = "/api/v3/clusters/%s/client-conf" % fsid
        res = self.do_request(
            "GET", get_ceph_conf_url, headers=self._headers)
        return_val = res.read()
        if not return_val:
            return {}
        data = jsonutils.loads(return_val)
        return data

    def get_ceph_keyring_content(self, fsid, app_name, user_name):
        """
        params={
            fsid: ceph_cluster_id,
            app_name: device_name,
            user_name; cinder_user/glance_user
        }
        Get ceph keyring content.
        GET /api/v3/clusters/<fsid>/apps/<app_name>/cephx-users/<user_name>/keyring
        Return status:
            201: Normal status
        """
        get_ceph_keyring_url = \
            "/api/v3/clusters/%s/apps/%s/cephx-users/%s/keyring" % \
            (fsid, app_name, user_name)
        res = self.do_request(
            "GET", get_ceph_keyring_url, headers=self._headers)
        return_val = res.read()
        if not return_val:
            return {}
        data = jsonutils.loads(return_val)
        return data

    def config_ceph_device(self, fsid, template_file):
        """
        Config Ceph Device
        POST https://<ip>:<port>/api/v3/clusters/<fsid>
        Input:
            {'excel_file': '/xxx/ZSTOR-ZMS-TEMPLATE.xls'}
        Output:
            {"request_id": "2437e4e1-3b27-4db1-b148-74d389e21c23"}
        Asynchronous interface. Needs to query the progress.
        """
        (content_type, body) = self.encode_multipart_formdata_for_excel(
            {'excel_file': template_file}
        )
        self._headers['Content-Type'] = content_type
        self._headers['Accept'] = '*/*'
        config_url = "/api/v3/clusters/%s" % fsid
        res = self.do_request("POST",
                              config_url,
                              body=body,
                              headers=self._headers)
        return_val = res.read()
        if not return_val:
            return {}
        data = jsonutils.loads(return_val)
        if not isinstance(data, dict):
            return {"message": data}
        return data

    def get_ceph_keys_content(self, fsid, app_name, ):
        get_ceph_keys_url = \
            "/api/v3/clusters/%s/apps/%s/cephx-users" % (fsid, app_name)
        res = self.do_request(
            "GET", get_ceph_keys_url, headers=self._headers)
        return_val = res.read()
        if not return_val:
            return {}
        data = jsonutils.loads(return_val)
        return data


class PlacementClient(TecsClient):
    """A client for the Registry image metadata service."""

    DEFAULT_PORT = 5000

    def __init__(self, host=None, port=None,
                 identity_headers=None, global_request_id='', **kwargs):
        """
        """
        # NOTE (dprince): by default base client overwrites host and port
        # settings when using keystone. configure_via_auth=False disables
        # this behaviour to ensure we still send requests to the Registry API
        self.identity_headers = identity_headers
        self.global_request_id = global_request_id
        TecsClient.__init__(self, host, port,
                            configure_via_auth=False,
                            key_file=self.key_file,
                            cert_file=self.cert_file,
                            use_ssl=True, insecure=True,
                            global_request_id=self.global_request_id,
                            **kwargs)

    def get_placement_azs(self, token_id):
        headers = {
            'Accept': 'application/json',
            'OpenStack-API-Version': 'placement 1.17',
            'X-Auth-Token': token_id
        }
        res = self.do_request(
            "GET", "system_availability_zones",
            headers=headers)
        return jsonutils.loads(res.read())


class CinderClient(TecsClient):
    """A client for the Registry image metadata service."""

    DEFAULT_PORT = 5000

    def __init__(self, host=None, port=None,
                 identity_headers=None, global_request_id='', **kwargs):
        """
        """
        # NOTE (dprince): by default base client overwrites host and port
        # settings when using keystone. configure_via_auth=False disables
        # this behaviour to ensure we still send requests to the Registry API
        self.identity_headers = identity_headers
        self.global_request_id = global_request_id
        TecsClient.__init__(self, host, port,
                            configure_via_auth=False,
                            key_file=self.key_file,
                            cert_file=self.cert_file,
                            use_ssl=True, insecure=True,
                            global_request_id=self.global_request_id,
                            **kwargs)

    def get_cinder_list(self, token_id, endpoint):
        headers = {
            'User-Agent': 'python-cinderclient',
            'Accept': 'application/json',
            'X-Auth-Token': token_id
        }
        params = {'all_tenants': 1}
        res = self.do_request(
            "GET", "%s/volumes/detail" % endpoint,
            headers=headers, params=params)
        return jsonutils.loads(res.read())

    def check_cinder_used(self, token_id, endpoint, cinder_backend_index):
        headers = {
            'User-Agent': 'python-cinderclient',
            'Accept': 'application/json',
            'X-Auth-Token': token_id
        }
        params = {'all_tenants': 1}
        res = self.do_request(
            "GET", "%s/os-hosts/%s/info" % (endpoint, cinder_backend_index),
            headers=headers, params=params)
        return jsonutils.loads(res.read())

    def get_cinder_type_list(self, token_id, endpoint):
        headers = {
            'User-Agent': 'python-cinderclient',
            'Accept': 'application/json',
            'X-Auth-Token': token_id
        }
        params = {}
        res = self.do_request(
            "GET", "%s/types" % endpoint,
            headers=headers, params=params)
        return jsonutils.loads(res.read())


class BarbicanClient(TecsClient):
    """A client for the Registry image metadata service."""

    DEFAULT_PORT = 5000

    def __init__(self, host=None, port=None,
                 identity_headers=None, global_request_id='', **kwargs):
        """
        """
        # NOTE (dprince): by default base client overwrites host and port
        # settings when using keystone. configure_via_auth=False disables
        # this behaviour to ensure we still send requests to the Registry API
        self.identity_headers = identity_headers
        self.global_request_id = global_request_id
        TecsClient.__init__(self, host, port,
                            configure_via_auth=False,
                            key_file=self.key_file,
                            cert_file=self.cert_file,
                            use_ssl=True, insecure=True,
                            global_request_id=self.global_request_id,
                            **kwargs)

    def get_secret_list(self, token_id):
        headers = {
            'User-Agent': 'python-barbicanclient',
            'Accept': 'application/json',
            'X-Auth-Token': token_id
        }
        secrets = []
        limit = 10
        offset = 0
        params = {'offset': offset, 'limit': limit, 'sort': 'created'}
        url = "/v1/secrets"
        res = self.do_request("GET", url, headers=headers, params=params)
        result = jsonutils.loads(res.read())
        secrets.extend(result.get('secrets', []))
        total_num = result.get('total', 10)
        left_num = total_num - limit
        while left_num >= 0:
            offset = offset + limit
            params = {'offset': offset, 'limit': limit, 'sort': 'created'}
            url = "/v1/secrets"
            res = self.do_request("GET", url, headers=headers, params=params)
            result = jsonutils.loads(res.read())
            secrets.extend(result.get('secrets', []))
            left_num = left_num - limit
        return secrets

    def get_secret_type(self, token_id, secret_ref):
        headers = {
            'User-Agent': 'python-barbicanclient',
            'Accept': 'application/json',
            'X-Auth-Token': token_id
        }
        secret_id = secret_ref.split('/')[-1]
        res = self.do_request(
            "GET", "/v1/secrets/%s/metadata" % secret_id, headers=headers)
        return jsonutils.loads(res.read()).get('metadata', {}).get(
            'secrettype', '')

    def post_secret(self, token_id, kwargs):
        headers = {
            'User-Agent': 'python-barbicanclient',
            'Content-Type': 'application/json',
            'X-Auth-Token': token_id
        }
        res = self.do_request(
            "POST", "/v1/secrets", headers=headers,
            body=jsonutils.dumps(kwargs))
        return jsonutils.loads(res.read())

    def post_secret_type(self, token_id, secret_id, secrettype):
        headers = {
            'User-Agent': 'python-barbicanclient',
            'Content-Type': 'application/json',
            'X-Auth-Token': token_id
        }
        content = {'key': 'secrettype',
                   'value': secrettype}
        res = self.do_request(
            "POST", "/v1/secrets/%s/metadata" % secret_id,
            headers=headers, body=jsonutils.dumps(content))
        return jsonutils.loads(res.read())

    def delete_secret(self, token_id, secret_id):
        '''
        secret_ref = "https://10.43.203.141:9311/v1/secrets/
        ceae3ec9-24f6-4124-8f11-c662123e2a0a"
        split uuid of secret_ref
        '''
        headers = {
            'User-Agent': 'python-barbicanclient',
            'X-Auth-Token': token_id
        }
        self.do_request(
            "DELETE", "/v1/secrets/%s" % secret_id, headers=headers)
        return


class CyborgClient(TecsClient):
    """A client for the Registry cyborg service."""

    DEFAULT_PORT = 6666

    def __init__(self, host=None, port=None,
                 identity_headers=None, **kwargs):
        """
        """
        # NOTE (dprince): by default base client overwrites host and port
        # settings when using keystone. configure_via_auth=False disables
        # this behaviour to ensure we still send requests to the Registry API
        self.identity_headers = identity_headers
        TecsClient.__init__(self, host, port,
                            configure_via_auth=False,
                            key_file=self.key_file,
                            cert_file=self.cert_file,
                            use_ssl=True, insecure=True, **kwargs)

    def do_request(self, method, action, **kwargs):
        try:
            kwargs['headers'] = kwargs.get('headers', {})
            kwargs['headers'].update(self.identity_headers or {})
            res = super(CyborgClient, self).do_request(
                method, action, **kwargs)
            status = res.status
            request_id = res.getheader('x-openstack-request-id')
            msg = ("Cyborg request %(method)s %(action)s "
                   "HTTP %(status)s request id %(request_id)s" %
                   {'method': method, 'action': action,
                    'status': status, 'request_id': request_id})
            LOG.debug(msg)

        except Exception as exc:
            with excutils.save_and_reraise_exception():
                exc_name = exc.__class__.__name__
                LOG.exception(_LE("Cyborg client request %(method)s "
                                  "%(action)s raised %(exc_name)s"),
                              {'method': method, 'action': action,
                               'exc_name': exc_name})
        return res

    def get_tecs_devices_list(self, token_id):
        headers = {
            'User-Agent': 'python-cyborgclient',
            'Accept': 'application/json',
            'X-Auth-Token': token_id
        }

        params = {
            'type': 'GPU',
            'ret_in_use_flag': 1
        }

        res = self.do_request(
            "GET", "/v2/tecs_devices", headers=headers, params=params)
        drop_name = 'BaremetalNode_'
        return list(filter(lambda i: not i['name'].startswith(drop_name),
                           jsonutils.loads(res.read()).get('devices', [])))


class PaaSClient(TecsEnhanceClient):
    """A client for the paas service."""

    def __init__(self):
        """
        get paas internal endpoint by service type 'paas'.
        """
        super(PaaSClient, self).__init__('paas')

    def paas_config(self, backend_conf):
        headers = {
            'Content-Type': 'application/json'
        }
        res = self.do_request(
            "PATCH", "/pconf/v1/confs", headers=headers,
            body=jsonutils.dumps(backend_conf))
        return res.status

    def get_paas_backend_status(self, backend_name=""):
        """
        :return:
        {
            "csiplugins": [{
                    "name": backend_name, # backend name
                    "type": "ceph", # backend type
                    "volume_count": 30, # used volume count
                    "status": "OK" # storage cluster status
                }
            ]
        }
        """
        headers = {
            'Content-Type': 'application/json'
        }
        url = "/storage/v1/csiplugin"
        params = {} if not backend_name else {"name": backend_name}
        res = self.do_request("GET", url, headers=headers, params=params)
        return jsonutils.loads(res.read())

    def update_tree_config(self, items):
        headers = {
            'Content-Type': 'application/json'
        }
        req_body = {
            "application": "Global",
            "operation": {
                "treeOperKey": "edit-config",
                "treeOperValue": "modify"},
            "subtreeFilter": [],
            "confs": [
                {
                    "items": items
                }
            ]
        }
        params = {"neednotify": "true"}
        url = "/pconf/v1/tenants/admin/treeconfs"
        res = self.do_request(
            "PATCH", url, params=params,
            headers=headers, body=jsonutils.dumps(req_body))
        return res

    def get_tree_config(self):
        headers = {
            'Content-Type': 'application/json'
        }
        url = "/pconf/v1/tenants/admin/treeconfs"
        params = {"application": "Global"}
        res = self.do_request("GET", url, headers=headers, params=params)
        return jsonutils.loads(res.read())

    def get_global_status(self):
        headers = {
            'Content-Type': 'application/json'
        }
        url = "/pconf/v1/tenants/admin/treeconfs"
        params = {"application": "status_Global"}
        res = self.do_request("GET", url, headers=headers, params=params)
        return jsonutils.loads(res.read())


class KeystoneEnhanceClient(KeystoneClient):
    def __init__(self, use_ssl=True):
        self.password = aes.aes_decrypt(CONF.password)
        self.username = "daisy"
        self.component_type = 'identity'
        self.keystone_config = self.get_internal_vip()
        self.keystone_host = self.keystone_config["keystone_host"]
        self.project = self.keystone_config["project"]
        self.component_type = 'identity'
        self.token_id = ''
        super(KeystoneEnhanceClient, self).__init__(host=self.keystone_host,
                                                    use_ssl=use_ssl)

    def get_internal_vip(self):
        """
        :return: keystone config
        keystone_config = {'keystone_host': 'internal-vip',
                       'use_ssl': True,
                       'project': 'services'}
        """
        req = webob.Request.blank('/')
        req.context = RequestContext(is_admin=True,
                                     user='fake user',
                                     project_id='fake tenant')
        return common.get_keystone_config(req)

    @KeystoneClient.refresh_token
    def get_headers(self):
        headers = {
            'User-Agent': 'python-keystoneclient',
            'Accept': 'application/json',
            'X-Auth-Token': self.token_id
        }
        return headers

    def get_token_info(self):
        if not self.token_id:
            keystone_info = self.get_token_info_tecs_component(
                self.component_type, self.password, self.username, self.project)
            self.token_id = keystone_info['token_id']
            self.token_expired_at = keystone_info['token_expired_at']
            self.tenant_id = keystone_info['tenant_id']
            self.api_version_path = keystone_info.get("api_version_path")

    def get_roles(self):
        self.get_token_info()
        role_res = self.do_request("GET",
                                   "%s/roles" % self.api_version_path,
                                   headers=self.get_headers(),
                                   params={"include_implied": 0})
        return jsonutils.loads(role_res.read())

    def get_projects(self):
        self.get_token_info()
        project_res = self.do_request("GET",
                                      "%s/projects" % self.api_version_path,
                                      headers=self.get_headers())
        return jsonutils.loads(project_res.read())

    def get_domains(self):
        self.get_token_info()
        domains_res = self.do_request("GET",
                                      "%s/domains" % self.api_version_path,
                                      headers=self.get_headers())

        return jsonutils.loads(domains_res.read()).get('domains', [])

    def get_no_used_domains(self):
        ldap_domains = []
        self.get_token_info()
        domains_res = self.do_request("GET",
                                      "%s/domains" % self.api_version_path,
                                      headers=self.get_headers())
        idps_res = self.do_request("GET",
                                   "%s/OS-FEDERATION/identity_providers"
                                   % self.api_version_path,
                                   headers=self.get_headers(),
                                   params={'include_driver': True})
        domains = jsonutils.loads(domains_res.read()).get('domains', [])

        idps = jsonutils.loads(idps_res.read()).get('identity_providers', [])
        idp_used_domain_ids = [idp['domain_id'] for idp in idps]

        if domains:
            for domain in domains:
                domain_id = domain.get('id', '')
                domain_docking = domain.get('docking', '')
                # if idp already used or default domain, filter this domain
                if domain_id in idp_used_domain_ids or domain_docking != '' \
                        or domain.get('id') == 'default':
                    continue
                try:
                    domain_config_res = \
                        self.do_request("GET",
                                        "%s/domains/%s/config"
                                        % (self.api_version_path, domain_id),
                                        headers=self.get_headers(),
                                        params={'include_default': True})
                    domain_config = jsonutils.loads(domain_config_res.read())
                    if domain_config.get('config', {}).get('identity', {}) \
                            .get('driver', '') == 'ldap':
                        # if ldap already used, filter this domain
                        continue
                    ldap_domains.append(domain)
                except exception.NotFound:
                    LOG.debug('domain: %s do not find config' % domain['name'])
                    ldap_domains.append(domain)
        return ldap_domains

    def get_ldap_configs(self):
        ldap_configs = []
        self.get_token_info()
        res = self.do_request("GET", "%s/domains" % self.api_version_path,
                              headers=self.get_headers())
        domains = jsonutils.loads(res.read()).get('domains', [])
        if domains:
            for domain in domains:
                domain_id = domain.get('id', '')
                try:
                    domain_config_res = \
                        self.do_request("GET",
                                        "%s/domains/%s/config"
                                        % (self.api_version_path, domain_id),
                                        headers=self.get_headers(),
                                        params={'include_default': True})
                    domain_config = jsonutils.loads(domain_config_res.read())
                    if domain_config.get('config', {}).get('identity', {}) \
                            .get('driver', '') == 'ldap':
                        ldap_config = domain_config.get('config').get('ldap')
                        ldap_config.update({'domain_id': domain_id,
                                            'domain_name': domain.get('name')})
                        ldap_configs.append(ldap_config)
                except exception.NotFound:
                    LOG.debug('domain: %s do not find config' % domain['name'])
                    pass
        return ldap_configs

    def get_ldap_config(self, domain_id):
        self.get_token_info()
        domain_config_res = \
            self.do_request("GET",
                            "%s/domains/%s/config"
                            % (self.api_version_path, domain_id),
                            headers=self.get_headers())
        return jsonutils.loads(domain_config_res.read())

    def get_default_ldap_config(self):
        self.get_token_info()
        domain_config_res = \
            self.do_request("GET",
                            "%s/domains/config/default"
                            % (self.api_version_path),
                            headers=self.get_headers())
        return jsonutils.loads(domain_config_res.read())

    def set_domain_config(self, domain_id, encrypt_domain_config,
                          cipher_id, encrypt_aes_key):
        body = {
            "content": encrypt_domain_config,
        }
        self.get_token_info()
        headers = self.get_headers()
        headers['k-cipher-id'] = cipher_id
        headers['k-req-encrypt'] = "true"
        headers['k-symmetric-algorithm'] = 'aes_cbc_pkcs7'
        headers['k-symmetric-key'] = encrypt_aes_key

        self.do_request(
            "PATCH",
            "%s/domains/%s/config" % (self.api_version_path, domain_id),
            headers=headers,
            body=jsonutils.dumps(body)
        )

    def delete_domain_config(self, domain_id):
        self.get_token_info()
        self.do_request(
            "DELETE",
            "%s/domains/%s/config" % (self.api_version_path, domain_id),
            headers=self.get_headers())


class vSANClient(TecsEnhanceClient):
    def __init__(self, project=None):
        super(vSANClient, self).__init__('vsan', use_ssl=False)

    @TecsEnhanceClient.refresh_token
    def get_headers(self, api_version="1"):
        headers = {
            'Content-Type': 'application/json'
        }
        return headers

    def config_vsan(self, template_file):
        """
        Config vSAN
        POST http://<ip>:<port>/api/v1/system/cluster_configs
        Input:
            {'excel_file': '/xxx/xxx'}
        Output:
            {u'header': {u'msg': u'success', u'ret': u'0'},
             u'data': {'timeout': 600}}

        Asynchronous interface. Needs to query the progress.
        """
        (content_type, body) = self.\
            encode_multipart_formdata_for_excel({'excel_file': template_file})
        headers = {
            'Content-Type': content_type,
            'Accept': '*/*'
        }
        config_url = "/api/v1/system/cluster_configs"
        res = self.do_request("POST",
                              config_url,
                              body=body,
                              headers=headers)
        return jsonutils.loads(res.read())

    def query_config_progress(self):
        url = "/api/v1/system/cluster_configs/progress"
        res = self.do_request("GET", url,
                              headers=self.get_headers())
        return jsonutils.loads(res.read())

    def config_ntp_server(self, cluster_name, content):
        config_url = '/api/v2/clusters/%s/ntp' % cluster_name
        res = self.do_request('POST', config_url,
                              body=jsonutils.dumps(content),
                              headers=self.get_headers())
        return jsonutils.loads(res.read())
