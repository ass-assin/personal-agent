# Copyright 2012 Nebula, Inc.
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
# flake8: noqa
import ast
import json
import base64
from Crypto.Cipher import AES
import logging
import time
import datetime
from importlib import import_module

from django import shortcuts
from django.contrib import auth
from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse

from django.views.generic import TemplateView
from django.views.decorators.http import require_http_methods
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.cache import never_cache  # noqa

import horizon
from horizon import base

from openstack_dashboard import api
from openstack_dashboard.dashboards.calla.calla_api import views as calla_views
from openstack_dashboard.dashboards.calla.calla_api import token_cache
from openstack_auth import utils as auth_utils
from openstack_dashboard.dashboards.environment.common import encrypt
from openstack_dashboard.auth_backend import backend
from openstack_dashboard.utils.horizon_conf import HORIZON_CONF

LOG = logging.getLogger(__name__)

SETTINGS_FILE = '/etc/openstack-dashboard/local_settings'

RECENT_USED_DATA = []
MAX_RECENT_USED_DATA_LEN = 999
ManageDaisy = token_cache.ROLE_MANAGE_DAISY


def check_encrypt_data_used(encrypt_data):
    if encrypt_data in RECENT_USED_DATA:
        return True
    else:
        RECENT_USED_DATA.append(encrypt_data)
        if len(RECENT_USED_DATA) > MAX_RECENT_USED_DATA_LEN:
            RECENT_USED_DATA.pop(0)
        return False


@csrf_exempt
def modify_password(request, user_id, user_name):
    real_ip = request.environ.get('HTTP_X_REAL_IP', '')
    data = json.loads(request.body)
    encrypt_data = data.get('encrypt_pwd')
    cipher_id = data.get('cipher_id')
    session_id = data.get('sessionid')
    encrypt_cbckey = data.get('encrypt_key')
    global_request_id = request.environ.get('HTTP_X_OPENSTACK_REQUEST_ID', '')
    status_code = 200
    try:
        api.keystone.KeystoneClient(
            global_request_id=global_request_id,
            is_raise=False).modify_keystone_password(
            user_id, real_ip, session_id, encrypt_data,
            cipher_id, encrypt_cbckey)
        add_change_pw_log(request, "success", '', user_name)
        return HttpResponse(json.dumps({'msg': ''}), status=status_code)
    except Exception as e:
        return modify_password_exception(request, user_name, e)


def modify_password_exception(request, user_name, e):
    status_code = 403
    default_error_msg = 'Invalid Certificate'
    login_result = "failed"
    error_msg = ''
    try:
        error_msg = \
            json.loads(e.message).get('error', {}).get('message', "")
    except Exception:
        LOG.error("error message is not json format")
        error_msg = default_error_msg
        data = {'user_id': "", 'msg': error_msg}
    else:
        LOG.error('tecs_keystone_login message = %s' % e.message)
        if json.loads(e.message).get('error', {}).get('gvcode_required')\
                or 'Could not find Graphic verification code' in e.message:
            data = {
                'user_id': "",
                'msg': 'gvcode_required',
                'error_msg': error_msg}
        else:
            data = {'user_id': "", 'msg': default_error_msg}
    finally:
        add_change_pw_log(request, login_result, error_msg, user_name)
        return HttpResponse(json.dumps(data),
                            content_type="application/json",
                            status=status_code)


def add_change_pw_log(request, status, msg, user_name):
    params = {
        "name": "Change Password",
        "name_i18n": "Change Password",
        "target_id": "user",
        "target_type": "user",
        "target_name": "user",
        "params": user_name,
        "params_i18n": user_name,
        "status": status,
        "messages": msg
    }
    if (hasattr(request, 'session')) and (request.session.get('token')) and \
            (hasattr(request.session['token'], 'id')):
        token = request.session['token'].id
    elif HORIZON_CONF.TOGGLE_AUTH_TOKEN == "ON":
        token = token_cache.get_daisy_user_token_id()
    else:
        token = ''
    calla_views.add_task(request, params, token=token, user_name=user_name)


@csrf_exempt
def reset_password(request, user_id, user_name):
    return shortcuts.render(request, 'auth/pwd_reset.html',
                            {'user_id': user_id, 'user_name': user_name})


def get_user_home(user):
    dashboard = None
    if user.is_superuser:
        try:
            dashboard = horizon.get_dashboard('admin')
        except base.NotRegistered:
            pass

    if dashboard is None:
        dashboard = horizon.get_default_dashboard()

    return dashboard.get_absolute_url()


@csrf_exempt
def splash(request):
    return shortcuts.redirect("/dashboard/environment/")


def _get_keystone_ciphers(request):
    try:
        global_request_id = request.environ.get(
            'HTTP_X_OPENSTACK_REQUEST_ID', '')
        res = api.keystone.KeystoneClient(
            global_request_id=global_request_id).get_keystone_ciphers()
    except Exception as e:
        msg = "get tecs keystone ciphers failed."
        LOG.error("%s: %s", msg, e)
        return HttpResponse(msg, status=500)
    return HttpResponse(json.dumps(res),
                        content_type="application/json",
                        status=200)


@csrf_exempt
@require_http_methods(['POST'])
def get_keystone_ciphers_ex(request):
    return _get_keystone_ciphers(request)


@csrf_exempt
@require_http_methods(['POST'])
def get_keystone_ciphers(request):
    return _get_keystone_ciphers(request)


@csrf_exempt
def get_qr_code_for_login(request):
    try:
        global_request_id = request.environ.get(
            'HTTP_X_OPENSTACK_REQUEST_ID', '')
        data = json.loads(request.body)
        params = {
            'mvcode': {'user': {'id': data['userId']}}
        }
        res = api.keystone.KeystoneClient(
            global_request_id=global_request_id).get_qrcode_for_login(
            params, data['token_id'])
        LOG.info('get_qr_code_for_login res=%s' % res)
    except Exception as e:
        msg = "get qr code from keystone failed. %s" % e
        LOG.error(msg)
        err_msg = get_response_error_msg_4_receipt_login(e)
        data = {'msg': err_msg}
        return HttpResponse(json.dumps(data), status=403)
    return HttpResponse(json.dumps(res),
                        content_type="application/json",
                        status=200)


@csrf_exempt
def get_keystone_imagecode(request):
    try:
        global_request_id = request.environ.get(
            'HTTP_X_OPENSTACK_REQUEST_ID', '')
        data = {
            'gvcode': {
                'number': 6,
                'expiration': 60,
                'case_sensitive': False,
            }
        }
        res = api.keystone.KeystoneClient(
            global_request_id=global_request_id).get_gvcode_for_login(data)
        res_data = json.loads(res.read())
        session_id = ''
        if res.getheader('set-cookie', '').startswith('sessionid'):
            session_id = res.getheader('set-cookie').split('=')[1]
        res_data['sessionid'] = session_id
    except Exception as e:
        msg = "get tecs keystone imagecode failed"
        LOG.error("%s: %s", msg, e)
        return HttpResponse(msg, status=500)
    return HttpResponse(json.dumps(res_data),
                        content_type="application/json",
                        status=200)


def _check_gvcode_required(request, username, daisy_token_id):
    try:
        resp = {'required': False}
        real_ip = request.environ.get('HTTP_X_REAL_IP', '')
        global_request_id = request.environ.get('HTTP_X_OPENSTACK_REQUEST_ID', '')
        res = api.keystone.KeystoneClient(
            global_request_id=global_request_id).check_gvcode_for_ip(
                real_ip, daisy_token_id, real_ip)
        ip_data = json.loads(res.read())
        if ip_data and ip_data.get('ips') and ip_data['ips'][0].get('gvcode_required'):
            LOG.info('ip data for gvcode required: %s' % ip_data)
            resp['required'] = True
            data = {'msg': 'gvcode_required'}
            return HttpResponse(json.dumps(data), content_type="application/json",
                                status=403)
        else:
            request_body = json.loads(request.body)
            domain_id = request_body.get('domain_id')
            user_name = request_body.get('user_name')
            res = api.keystone.KeystoneClient(
                global_request_id=global_request_id).check_gvcode_for_user(
                    real_ip, daisy_token_id, domain_id, user_name)
            user_data = json.loads(res.read())
            for user_info in user_data.get('users', []):
                if user_info.get('name') != username:
                    continue
                if user_info.get('gvcode_required'):
                    LOG.info('user data for gvcode required: %s' % user_info)
                    resp['required'] = True
                    data = {'msg': 'gvcode_required'}
                    return HttpResponse(json.dumps(data),
                                        content_type="application/json", status=403)
    except Exception as e:
        msg = "Check gvcode required failed."
        LOG.error("%s: %s", msg, e)
        return HttpResponse(msg, status=500)
    return None


@csrf_exempt
def verify_image_code(request):
    data = json.loads(request.body)
    session_id = data["gvcode"]["sessionid"]
    id = data["gvcode"]["id"]
    passcode = data["gvcode"]["gv_code"]
    global_request_id = request.environ.get('HTTP_X_OPENSTACK_REQUEST_ID', '')
    LOG.info("session_id: %s, gvcodeid: %s, passcode: %s" %
             (session_id, id, passcode))
    try:
        api.keystone.KeystoneClient(
            global_request_id=global_request_id).verify_image_code(
            sessionid=session_id, id=id, passcode=passcode)
    except Exception as e:
        msg = "verify imagecode failed."
        LOG.error("%s: %s", msg, e)
        return HttpResponse(json.dumps({'msg': msg}),
                            content_type='application/json',
                            status=403)
    return HttpResponse(status=204)


def get_response_error_msg_4_receipt_login(except_insl):
    try:
        error_msg = ast.literal_eval(except_insl.message).get(
            'error', {}).get('message', 'Login failed.')
    except Exception:
        try:
            error_msg = json.loads(except_insl.message).get(
                'error', {}).get('message', "Login failed.")
        except Exception as e:
            LOG.error("get response error msg failed: %s" % e)
            error_msg = 'Login failed.'
    return error_msg


@csrf_exempt
def get_sms_code(request):
    data = json.loads(request.body)
    user_id = data["smscode"]["user"]["id"]
    auth_receipt = data["smscode"]["openstack_auth_receipt"]
    global_request_id = request.environ.get('HTTP_X_OPENSTACK_REQUEST_ID', '')
    try:
        res = api.keystone.KeystoneClient(
            global_request_id=global_request_id).get_sms_code(
            user_id=user_id, auth_receipt=auth_receipt)
    except Exception as e:
        msg = "get sms code failed. %s" % e
        LOG.error(msg)
        err_msg = get_response_error_msg_4_receipt_login(e)
        data = {'msg': err_msg}
        return HttpResponse(json.dumps(data),
                            content_type="application/json",
                            status=403)
    return HttpResponse(json.dumps(res),
                        content_type="application/json",
                        status=200)


@csrf_exempt
def receipt_login(request):
    data = json.loads(request.body)
    LOG.info('receipt_login data: %s' % data)
    auth_type = data['auth_type']
    auth_receipt = data["openstack_auth_receipt"]
    global_request_id = request.environ.get('HTTP_X_OPENSTACK_REQUEST_ID', '')
    real_ip = request.environ.get('HTTP_X_REAL_IP', '')
    if auth_type == 'sms':
        user = data['auth']["identity"]["smscode"]["user"]
        try:
           token, token_id = api.keystone.KeystoneClient(
                global_request_id=global_request_id).verify_sms_code(
                user['sms_code_id'], user['pass_code'],
                user['mobile_phone'], auth_receipt)
        except Exception as e:
            msg = 'SMS Code verified failed. %s' % e
            LOG.error(msg)
            err_msg = get_response_error_msg_4_receipt_login(e)
            data = {'msg': err_msg}
            return HttpResponse(json.dumps(data),
                                content_type="application/json",
                                status=403)
    elif auth_type == 'qrc':
        try:
            token, token_id = api.keystone.KeystoneClient(
                global_request_id=global_request_id).verify_login_by_qr_code(
                auth_receipt, data['userId'], data['passCode'],
                data['qrId'], data['qrSessionId'], real_ip)
        except Exception as e:
            msg = 'QR Code verified failed: %s' % e
            LOG.error(msg)
            err_msg = get_response_error_msg_4_receipt_login(e)
            data = {'msg': err_msg}
            LOG.error('data=%s' % data)
            return HttpResponse(json.dumps(data),
                                content_type="application/json",
                                status=403)
    return parse_keystone_login_response(request, token_id, [], token_body=token)


@require_http_methods(['POST'])
@csrf_exempt
def auth_tokens(request):
    status_code = 200
    body = json.loads(request.body)
    result = []
    global_request_id = request.environ.get('HTTP_X_OPENSTACK_REQUEST_ID', '')
    try:
        result = api.keystone.KeystoneClient(
            global_request_id=global_request_id).auth_tokens(body)
    except Exception as e:
        status_code = 401
        msg = "get keystone token for external failed %s" % e
        LOG.error(msg)
    return HttpResponse(json.dumps({"result": result}),
                        content_type="application/json",
                        status=status_code)


def get_tecs_keystone_token(request, data):
    real_ip = request.environ.get('HTTP_X_REAL_IP', '')
    cipher_id = data.get('cipher_id')
    session_id = data.get('sessionid')
    global_request_id = request.environ.get('HTTP_X_OPENSTACK_REQUEST_ID', '')
    LOG.info('cipher_id: %s, session_id: %s' % (cipher_id, session_id))
    if cipher_id:
        encrypt_data = data.get('encrypt_pwd')
        encrypt_cbckey = data.get('encrypt_key')

        if check_encrypt_data_used(encrypt_data):
            LOG.warning('Encrypt data exists in recent used data')
        result = api.keystone.KeystoneClient(
            global_request_id=global_request_id,
            **{'is_raise': False}).get_keystone_token_for_login(
            encrypt_data=encrypt_data,
            cipher_id=cipher_id,
            real_ip=real_ip,
            session_id=session_id,
            encrypt_cbckey=encrypt_cbckey
        )
    else:
        result = api.keystone.KeystoneClient(
            global_request_id=global_request_id,
            **{'is_raise': False}).get_keystone_token_for_login(
            real_ip=real_ip,
            plain_text=json.loads(data.get('encrypt_pwd'))
        )
    return result


def delete_sessions(keys):
    engine = import_module(settings.SESSION_ENGINE)
    session_store = engine.SessionStore()
    for key in keys:
        LOG.info('delete session %s', key)
        session_store.delete(key)


def delete_old_sessions_from_cache(user_name, session_key, session_list):
    old_keys = [key for key in session_list if key != session_key]
    delete_sessions(old_keys)
    user_session = cache.get('user_session', {})
    user_session.update({user_name: [session_key]})
    LOG.info("user session is %s after delete." % user_session)
    cache.set('user_session', user_session, None)


def get_session_list_from_cache(user_name):
    if not cache.get('user_session', {}):
        cache.set('user_session', {}, None)
    user_session = cache.get('user_session', {})
    return user_session.get(user_name, [])


def update_user_session_to_cache(request):
    user_name = request.user.username
    session_key = request.session.session_key

    user_session = cache.get('user_session', {})
    exist_sessions = user_session.get(user_name, [])
    if session_key not in exist_sessions:
        delete_sessions(exist_sessions)
        user_session.update({user_name: [session_key]})
        cache.set('user_session', user_session, None)

    user_expiry = cache.get('user_expiry', {})
    user_expiry.update({user_name: int(time.time()),
                        'idle_timeout': getattr(settings, 'IDLE_TIMEOUT', 60) * 60})
    cache.set('user_expiry', user_expiry, None)
    LOG.info("after user %s login, user_session is %s, user_expiry is %s",
             user_name, user_session, user_expiry)

def clean_user_cache(username):
    user_session = cache.get('user_session', {})
    if username in user_session.keys():
        delete_sessions(user_session[username])
        del user_session[username]
        cache.set('user_session', user_session, None)
    user_expiry = cache.get('user_expiry', {})
    if username in user_expiry.keys():
        del user_expiry[username]
        cache.set('user_expiry', user_expiry, None)
    user_session_p = cache.get('user_session_p', {})
    if username in user_session_p.keys():
        del user_session_p[username]
        cache.set('user_session_p', user_session_p, None)


def get_deploy_scenarios(request):
    tcf_scenario_id = None
    menu_data = []
    deploy_scenarios = api.daisy.get_deploy_scenarios(request)
    if deploy_scenarios:
        menu_config = getattr(deploy_scenarios, 'menu_config', {})
        menu_data = menu_config.get('menu', [])
        tcf_scenario_id = deploy_scenarios.tcf_scenario_id
    return tcf_scenario_id, menu_data


def add_log(request, username, action, status, message):
    params = {
        "name": action,
        "name_i18n": action,
        "target_id": "user",
        "target_type": "user",
        "target_name": "user",
        "params": username or request.user.username,
        "params_i18n": username or request.user.username,
        "status": status,
        "messages": message
    }
    if (hasattr(request, 'session')) and (request.session.get('token')) and \
            (hasattr(request.session['token'], 'id')):
        token = request.session['token'].id
    elif HORIZON_CONF.TOGGLE_AUTH_TOKEN == "ON":
        token = token_cache.get_daisy_user_token_id()
    else:
        token = ''
    calla_views.add_task(request, params, token=token)


@require_http_methods(['POST'])
@csrf_exempt
def force_logout(request):
    status_code = 200
    body = json.loads(request.body)
    user_name = body.get('username', '')
    session_key = body.get('session_key', '')
    session_list = get_session_list_from_cache(user_name)
    if session_key not in session_list:
        data = {'user_id': "",
                'msg': 'The request you have made requires authentication.'}
        auth.logout(request)
        return HttpResponse(json.dumps(data),
                            content_type="application/json",
                            status=403)
    else:
        delete_old_sessions_from_cache(user_name, session_key, session_list)
    roles = request.user.roles
    deploy_scenarios = get_deploy_scenarios(request)
    add_log(request, request.user.username, 'Logout', 'success', 'force logout')
    csrf = request.META.get('CSRF_COOKIE', '')
    return HttpResponse(json.dumps({'msg': '', 'roles': roles,
                                    'tcf_scenario_id': deploy_scenarios[0],
                                    'menu_data': deploy_scenarios[1],
                                    'csrf_cookie': csrf}),
                        status=status_code)


def parse_keystone_login_response(
        request, token_id, user_rights, token_body=None, force_login=False):
    keystone_auth = backend.KeystoneBackend()
    user = keystone_auth.authenticate(request, token_id=token_id, token_data=token_body)
    user.backend = "openstack_dashboard.auth_backend.backend.KeystoneBackend"
    username = user.username
    try:
        daisy_token = token_cache.get_daisy_token()
        login_roles, expect_roles = _get_user_login_roles(user_rights, daisy_token)
        if not login_roles:
            LOG.warning('refresh daisy token and check user roles again')
            daisy_token = token_cache.refresh_daisy_token()
            login_roles, expect_roles = _get_user_login_roles(user_rights, daisy_token)
        if not login_roles:
            msg = 'user %s has no login permission' % username
            LOG.error("%s: missing roles %s", msg, expect_roles)
            add_log(request, username, 'Login', "failed", msg)
            return HttpResponse(json.dumps({'msg': msg}),
                                content_type="application/json", status=403)
        if HORIZON_CONF.TOGGLE_AUTH_TOKEN != "ON":
            roles = [{'name': r} for r in login_roles]
            return HttpResponse(json.dumps({'msg': '', 'roles': roles}),
                                content_type="application/json", status=200)
    except Exception as e:
        msg = "keystone login failed"
        LOG.error("%s: %s", msg, e)
        add_log(request, username, 'Login', "failed", msg)
        return HttpResponse(json.dumps({'msg': msg}), status=500)

    rsp = _check_user_session(request, username, user_rights, force_login)
    if rsp:
        add_log(request, username, 'Login', "failed",
                'user has logged in or max session reached')
        return rsp
    rsp = _check_gvcode_required(request, username, daisy_token.id)
    if rsp:
        add_log(request, username, 'Login', "failed", 'check gvcode required failed')
        return rsp
    rsp = _check_password_expiry(request, username, user_rights, daisy_token.id)
    if rsp:
        add_log(request, username, 'Login', "failed", 'check password expiry failed')
        return rsp

    # 请求cookie头没带session或session非法，request.user为匿名用户，登录成功后更新为User对象
    # 若session合法，request.user会由中间件反构为对应的User对象
    if request.user.is_authenticated and request.user.username != username:
        # 请求cookie头session用户和请求体中要登录的用户不一致，后续调用auth.login时，
        # django为避免复用其他用户的session，会将session清空，从而导致session用户退出
        LOG.error('user session mixing: login request has session %s and '
                  'session user is %s, but login user in body is %s',
                  request.session.session_key, request.user.username, username)
        add_log(request, username, 'Login', "failed", 'user session mixing')
        return HttpResponse(json.dumps({'msg': 'user session mixing'}),
                            content_type="application/json", status=403)

    backend.set_session_from_user(request, user)
    request.session['login_time'] = int(time.time())
    auth.login(request, user)
    update_user_session_to_cache(request)
    LOG.info("%s %s success", username, 'force login' if force_login else 'login')
    add_log(request, username, 'Login', 'success', 'force login' if force_login else '')
    roles = [{'name': role} for role in user_rights]
    deploy_scenarios = get_deploy_scenarios(request)
    csrf = request.META.get('CSRF_COOKIE', '')
    return HttpResponse(json.dumps({'msg': '', 'roles': roles,
                                    'tcf_scenario_id': deploy_scenarios[0],
                                    'menu_data': deploy_scenarios[1],
                                    'user_rights': user_rights,
                                    'csrf_cookie': csrf}),
                        content_type="application/json",
                        status=200)


def _check_user_session(request, username, user_rights, force_login=False):
    user_session = cache.get('user_session', {})
    logged_sessions = user_session.get(username, [])
    if request.session.session_key in logged_sessions:
        # 登录请求的cookie头包含合法的session，用户已经登录过了
        LOG.warning('user %s login with exist session %s',
                    username, request.session.session_key)
        return None
    if len(logged_sessions) > 0:
        LOG.info('user %s logged sessions %s, current request force_login is %s',
                 username, logged_sessions, force_login)
        if not force_login:
            LOG.info("user %s has logged in on other client, notify force logout?",
                     username)
            data = {
                'msg': 'force logout',
                'user_rights': user_rights
            }
            return HttpResponse(json.dumps(data), content_type="application/json",
                                status=403)
    else:
        max_session = int(getattr(settings, "MAX_SESSION", 1))
        users = [u for u in user_session.keys()]
        LOG.info("max session %s, already logged users %s", max_session, users)
        if len(users) >= max_session:
            LOG.info("max session reached, user %s cannot login", username)
            error_msg = ("The number of logged in users is greater than the "
                         "set maximum number, unable to login")
            data = {'msg': 'max logged', 'error_msg': error_msg}
            return HttpResponse(json.dumps(data), content_type="application/json",
                                status=403)


def _get_user_login_roles(user_roles, daisy_token: token_cache.Token):
    expect_roles = [ManageDaisy] if daisy_token.has_role(ManageDaisy) \
        else ['admin', 'cluster_admin']
    login_roles = [r for r in user_roles if r in expect_roles]
    return login_roles, expect_roles


def _check_password_expiry(request, username, user_rights, daisy_token_id):
    global_request_id = request.environ.get('HTTP_X_OPENSTACK_REQUEST_ID', '')
    try:
        configs = api.keystone.KeystoneClient(
            global_request_id=global_request_id).get_configs(daisy_token_id)
        LOG.info('get keystone configs success: %s' % configs)
    except Exception as e:
        msg = 'get keystone configs failed.'
        LOG.error("%s: %s", msg, e)
        return HttpResponse(msg, status=500)
    user_info = api.keystone.KeystoneClient(
        global_request_id=global_request_id).get_user_info(daisy_token_id, username)
    set_days = configs.get('security_compliance', {}).get(
        'password_expires_prompt_days', 0)
    if user_info.get('password_expires_at', 0):
        password_expires_at = user_info['password_expires_at']
    else:
        password_expires_at = 0
    if set_days and password_expires_at:
        utc_format = '%Y-%m-%dT%H:%M:%S.%fZ'
        password_expires_dt = datetime.datetime.strptime(password_expires_at, utc_format)
        password_expires_stamp = time.mktime(password_expires_dt.timetuple())
        now_time_dt = datetime.datetime.now(datetime.UTC)
        now_time_stamp = time.mktime(now_time_dt.timetuple())
        remain_days = int((password_expires_stamp - now_time_stamp) / 86400)
        if remain_days <= set_days:
            roles = [{'name': role} for role in user_rights]
            deploy_scenarios = get_deploy_scenarios(request)
            data = {'msg': 'password expiry prompt', 'days': remain_days,
                    'roles': roles,
                    'tcf_scenario_id': deploy_scenarios[0],
                    'menu_data': deploy_scenarios[1],
                    'user_rights': user_rights}
            return HttpResponse(json.dumps(data), content_type="application/json",
                                status=403)
    return None


def get_keystone_configs(request, token_id):
    global_request_id = request.environ.get('HTTP_X_OPENSTACK_REQUEST_ID', '')
    try:
        configs = api.keystone.KeystoneClient(
            global_request_id=global_request_id).get_configs(token_id)
        LOG.info('get keystone configs success. %s' % configs)
        return configs
    except Exception as e:
        msg = 'get keystone configs failed.'
        LOG.error("%s: %s", msg, e)
        return HttpResponse(msg,
                            content_type="application/json",
                            status=500)


@csrf_exempt
def get_config_vip_info(request):
    status_code = 200
    if HORIZON_CONF.TOGGLE_AUTH_TOKEN == "ON":
        LOG.info('daisy vip has configured successfully')
        res = True
    else:
        LOG.info('daisy vip has not configured at present.')
        res = False
    return HttpResponse(json.dumps(res),
                        content_type="application/json",
                        status=status_code)


def clear_expiry_user_session(request):
    user_session = cache.get('user_session', {})
    user_expiry = cache.get('user_expiry', {})
    request.environ.get('HTTP_X_OPENSTACK_REQUEST_ID', '')
    for user in list(user_session.keys()):
        if user in user_expiry.keys():
            cur_time = int(time.time())
            last_activity = user_expiry.get(user, cur_time)
            idle_time = cur_time - last_activity
            idle_timeout = user_expiry.get('idle_timeout', 3600)
            if idle_time > idle_timeout:
                LOG.info('delete expired session of user %s when logging in, '
                         'current time is %s, last activity time is %s, '
                         'idle time is %s, idle timeout is %s',
                         user, cur_time, last_activity, idle_time, idle_timeout)
                clean_user_cache(user)
        else:
            LOG.info('clean up user without expiration time: %s', user)
            clean_user_cache(user)
    LOG.info("After deleting expiry session at login, the cache user session "
             "is %s, the cache user expiry is %s",
             cache.get('user_session', {}), cache.get('user_expiry', {}))


def unpad(data, block_size):
    padding_length = data[-1]
    if padding_length < 1 or padding_length > block_size:
        return data
    return data[:-padding_length]


def user_pword_record_wrapper(func):
    def record_user_pword_to_cache(request):
        result = func(request)
        try:
            if result.status_code != 200:
                return result
            data = json.loads(request.body)
            cipher_id = data.get('cipher_id')
            if cipher_id:
                cbc_key = encrypt.rsa_decrypt(
                    request, data['encrypt_key'], cipher_id)
                cbc_key = cbc_key.encode('utf-8')
                key, iv = cbc_key[16:], cbc_key[:16]
                d_aes = AES.new(key, AES.MODE_CBC, iv)
                decrypt_data = unpad(
                    d_aes.decrypt(base64.b64decode(data['encrypt_pwd'])), 16)
                user = json.loads(
                    decrypt_data)['auth']['identity']['password']['user']
                user_pword = base64.b64encode(user['password'].encode())
                user_name = request.user.username
                if not cache.get('user_session_p', {}):
                    cache.set('user_session_p', {}, None)
                user_session_p = cache.get('user_session_p', {})
                user_session_p.update({user_name: user_pword})
                cache.set('user_session_p', user_session_p, None)
                LOG.info('record user successfully')
        except Exception as e:
            LOG.warning('record user failed: %s', e)
        return result
    return record_user_pword_to_cache


@require_http_methods(['POST'])
@csrf_exempt
@user_pword_record_wrapper
def tecs_keystone_login(request):
    clear_expiry_user_session(request)

    status_code = 200
    error_msg = ''
    login_result = "failed"
    body = json.loads(request.body)
    username = body.get('username', "")
    force_login: bool = body.get('force_login', False)
    try:
        res = get_tecs_keystone_token(request, body)
    except Exception as e:
        status_code = 403
        need_add_log = True
        try:
            error_msg = json.loads(e.message).get(
                'error', {}).get('message', "")
        except Exception:
            LOG.error("error message is not json format")
            error_msg = 'Invalid Certificate'
            data = {'user_id': "", 'msg': error_msg}
            status_code = 403
        else:
            LOG.error('tecs_keystone_login message = %s' % e.message)
            if 'The password needs to be changed upon next login for user' \
                    in e.message:
                user_id = error_msg.split(': ')[1][:-1]
                LOG.info('need to change original password, '
                         'user id: {}'.format(user_id))
                data = {'user_id': user_id, 'msg': 'change_pwd'}
                need_add_log = False
            elif 'The password is expired and needs to be changed for user' in e.message:
                user_id = error_msg.split(': ')[1][:-1]
                LOG.info('The password is expired and need to '
                         'change user id: {}'.format(user_id))
                data = {'user_id': user_id, 'msg': 'password_expired'}
            elif 'The ip or account is locked' in error_msg:
                data = {'user_id': "", 'msg': 'user_lock'}
            elif 'The account is expired and Please contact your administrator' in \
                    error_msg:
                data = {'user_id': "", 'msg': 'account_expired'}
            elif json.loads(e.message).get('error', {}).get('gvcode_required')\
                    or 'Could not find Graphic verification code' in e.message:
                data = {
                    'user_id': "",
                    'msg': 'gvcode_required'}
            else:
                data = {'user_id': "", 'msg': 'Invalid Certificate'}
        finally:
            if need_add_log:
                add_log(request, username,'Login', login_result, error_msg)
            return HttpResponse(json.dumps(data),
                                content_type="application/json",
                                status=status_code)

    user_rights = []
    if res[0].get('token', {}).get('roles', []):
        user_rights = [role_assignment['name']
                       for role_assignment in res[0]['token']['roles']]
    LOG.info('User rights is %s' % user_rights)

    user_domain_name = 'Default'
    if res[0].get('token', {}).get(
            'user', {}).get('domain', {}).get('name', ''):
        user_domain_name = res[0]['token']['user']['domain']['name']
    LOG.info('User domain name is %s' % user_domain_name)
    if res[0].get('auth_type'):
        data = {
            'openstack_auth_receipt': res[0]['openstack_auth_receipt'],
            'user_id': res[0]['user_id'],
            'auth_type': res[0]['auth_type'],
            'msg': 'receipt', 'user_rights': user_rights
        }
        status_code = 403
        return HttpResponse(json.dumps(data),
                            content_type="application/json",
                            status=status_code)

    if not res[1]:
        LOG.error('Token_id is None. Response is %s' % res)
        error_msg = 'Invalid Certificate'
        add_log(request, username, 'Login', login_result, error_msg)
        data = {'user_id': "", 'msg': error_msg}
        return HttpResponse(json.dumps(data),
                            content_type="application/json",
                            status=403)
    return parse_keystone_login_response(
        request, res[1], user_rights, token_body=res[0], force_login=force_login)


@require_http_methods(['POST'])
def tecs_keystone_logout(request):
    LOG.info('logout username is ====> %s' % request.user.username)
    clean_user_cache(request.user.username)
    add_log(request, request.user.username, 'Logout', 'success', '')
    auth.logout(request)
    return HttpResponse('{"result":"success"}',
                        content_type="application/json", status=200)


@csrf_exempt
def language(request, language):
    last_url = request.META.get('HTTP_REFRESHURL', None)
    if not last_url:
        last_url = request.META.get('HTTP_REFERER', "/")
    response = shortcuts.redirect(last_url)
    response.set_cookie(settings.LANGUAGE_COOKIE_NAME, language,
                        secure=True, httponly=True,
                        path=settings.DAISY_COOKIE_PATH)
    return response


def version(request):
    status_code = 200
    daisy_info = {}
    try:
        daisy_version = api.daisy.daisy_version_get(request)
        daisy_info['daisy_version'] = daisy_version['version']
    except Exception:
        status_code = 500
        # messages.error(request, e)
    return HttpResponse(json.dumps(daisy_info),
                        content_type="application/json",
                        status=status_code)


@csrf_exempt
def set_session_config(request):
    data = json.loads(request.body)
# Started by AICoder, pid:uf0dfi2f68f488a147870b9e5051e704a9e3c70e
    if not all(isinstance(data.get(key), int) for key in \
        ['IDLE_TIMEOUT', 'MAX_TIMEOUT', 'MAX_SESSION']):
        msg = 'All parameters must be integers'
        LOG.error(msg)
        return HttpResponse(json.dumps(msg),
                            content_type="application/json",
                            status=400)
# Ended by AICoder, pid:uf0dfi2f68f488a147870b9e5051e704a9e3c70e
    idle_timeout = data['IDLE_TIMEOUT']
    max_timeout = data['MAX_TIMEOUT']
    max_session = data['MAX_SESSION']
    configs = {'IDLE_TIMEOUT': idle_timeout, 'MAX_TIMEOUT': max_timeout,
            'MAX_SESSION': max_session}
    try:
        api.daisy.session_config_set(request, **configs)
    except Exception as e:
        msg = "set session config failed."
        LOG.error("%s: %s", msg, e)
        return HttpResponse(msg,
                            content_type="application/json",
                            status=500)
    settings.MAX_SESSION = max_session
    settings.IDLE_TIMEOUT = idle_timeout
    settings.MAX_TIMEOUT = max_timeout
    return HttpResponse(json.dumps(configs),
                        content_type="application/json",
                        status=201)


@csrf_exempt
def get_session_config(request):
    configs = {}
    try:
        configs = api.daisy.session_config_get(request)
    except Exception as e:
        msg = "get session config failed."
        LOG.error("%s: %s", msg, e)
        return HttpResponse(msg,
                            content_type="application/json",
                            status=500)
    return HttpResponse(json.dumps(configs),
                        content_type="application/json",
                        status=200)


@csrf_exempt
def get_max_session(request):
    try:
        configs = api.daisy.session_config_get(request)
        max_session = configs.get('MAX_SESSION', 1)
    except Exception as e:
        msg = "get max session failed."
        LOG.error("%s: %s", msg, e)
        return HttpResponse(msg,
                            content_type="application/json",
                            status=500)
    return HttpResponse(json.dumps(max_session),
                        content_type="application/json",
                        status=200)


@never_cache
def get_login_username(request):
    user_name = ''
    if request.user.username:
        user_name = request.user.username
    return HttpResponse(json.dumps(user_name),
                        content_type="application/json",
                        status=200)


def token_refresh_wrapper(func):
    def refresh_token(request):
        resp = func(request)
        try:
            if resp.status_code != 200:
                return resp
            if not auth_utils.is_token_valid(request.user.token, margin=600):
                user_session_p = cache.get('user_session_p', {})
                username = request.user.username
                pword = user_session_p.get(username)
                if pword:
                    pword = base64.b64decode(pword).decode()
                    token = api.keystone.KeystoneClient().get_keystone_token(
                        pword, user=username)
                    user = backend.KeystoneBackend().authenticate(
                        request, token_id=token[1], token_data=token[0])
                    backend.set_session_from_user(request, user)
                    LOG.info('refresh token for user %s success', username)
        except Exception as e:
            LOG.warning('refresh token for user %s failed: %s', username, e)
            if not auth_utils.is_token_valid(request.user.token, margin=180):
                LOG.warning('user %s token is about to expire, temporarily '
                            'delay expiry time', username)
                request.user.token.delay_expiry(600)
                request.session.modified = True
        return resp

    return refresh_token


@token_refresh_wrapper
def session_time_out(request):
    status_code = 200
    if not request.user.is_authenticated:
        LOG.info('request not authenticated, session %s', request.session.session_key)
        status_code = 401
    return HttpResponse(json.dumps(""),
                        content_type="application/json",
                        status=status_code)


class ngconf(TemplateView):
    def get(self, request, **kwargs):
        return shortcuts.render(request, 'angular4.html', context=None)


@csrf_exempt
def get_help_info_json(request):
    res = {}
    try:
        with open("/usr/share/openstack-dashboard/static/angular4/assets/"
                  "help-info/helpinfo.json", "r") as f:
            res = f.read()
    except Exception as e:
        msg = "get help info json failed."
        LOG.error("%s: %s", msg, e)
        return HttpResponse(json.dumps(msg), status=500)
    return HttpResponse(json.dumps(res),
                        content_type="application/json",
                        status=200)


def csrf_failure(request, reason=""):
    LOG.error("%s csrf fail: %s", request.user.username or request.user, reason)
    if request.user.is_authenticated:
        LOG.info('clean user %s session cause csrf failure', request.user.username)
        clean_user_cache(request.user.username)
        add_log(request, request.user.username, 'Logout', 'success', 'csrf failure')
        auth.logout(request)
    return HttpResponse(json.dumps("csrf check fail"),
                        content_type="application/json",
                        status=403)
