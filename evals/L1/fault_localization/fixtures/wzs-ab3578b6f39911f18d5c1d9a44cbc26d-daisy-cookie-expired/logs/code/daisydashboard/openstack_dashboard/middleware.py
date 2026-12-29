# Copyright 2012 United States Government as represented by the
# Administrator of the National Aeronautics and Space Administration.
# All Rights Reserved.
#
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
"""
Middleware provided and used by Horizon.
"""

import json
import logging
import time

from django.conf import settings
from django.contrib.auth import REDIRECT_FIELD_NAME  # noqa
from django.contrib.auth.views import redirect_to_login  # noqa
from django.contrib import messages as django_messages
from django import http
from django import shortcuts
from django.utils.encoding import iri_to_uri  # noqa
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.middleware.csrf import CsrfViewMiddleware
from django.contrib import auth

from openstack_auth import utils as auth_utils
from openstack_auth import views as auth_views
import six

from horizon import exceptions
from horizon.utils import functions as utils

from django.core.cache import cache
from django.utils.deprecation import MiddlewareMixin
from openstack_dashboard.csrf import check_csrf
from openstack_dashboard.views import clean_user_cache
from openstack_dashboard.dashboards.calla.calla_api import token_cache
from openstack_dashboard import api
from openstack_dashboard.api import exception as api_exc


LOG = logging.getLogger(__name__)


class CookieCompatibilityMiddleware(MiddlewareMixin):
    """Middleware to handle cookie name changes with backward compatibility.

    This middleware ensures seamless upgrade/rollback by:
    1. Reading session from both new and legacy cookie names
    2. Writing session to both new and legacy cookie names
    3. Reading CSRF from both new and legacy cookie names (handled in csrf.py)
    4. Writing CSRF to both new and legacy cookie names

    This allows any version to work with cookies set by any other version.
    """

    def process_request(self, request):
        """Try to load session and CSRF from new cookie name, fall back to legacy."""
        new_cookie_name = settings.SESSION_COOKIE_NAME
        legacy_cookie_name = settings.LEGACY_SESSION_COOKIE_NAME

        # If new cookie doesn't exist but legacy does, copy it
        if new_cookie_name not in request.COOKIES \
                and legacy_cookie_name in request.COOKIES:
            request.COOKIES[new_cookie_name] = request.COOKIES[legacy_cookie_name]
            LOG.info(f"Loaded session from legacy cookie: {legacy_cookie_name}")

        # Handle CSRF cookie compatibility
        new_csrf_name = settings.CSRF_COOKIE_NAME
        legacy_csrf_name = settings.LEGACY_CSRF_COOKIE_NAME

        if new_csrf_name not in request.COOKIES \
                and legacy_csrf_name in request.COOKIES:
            # Ensure COOKIES is mutable
            if not isinstance(request.COOKIES, dict):
                request.COOKIES = request.COOKIES.copy()
            request.COOKIES[new_csrf_name] = request.COOKIES[legacy_csrf_name]
            LOG.info(f"Loaded CSRF from legacy cookie: {legacy_csrf_name}")

        return None

    def process_response(self, request, response):
        # Only process session and csrftoken when response status is 200
        if response.status_code != 200:
            return response

        # Handle logout: delete both new and legacy cookies
        if 'signout' in request.path_info:
            self._delete_legacy_session(response)
            self._delete_legacy_csrf(response)
        elif 'tecs_keystone' in request.path_info:
            # Login request: sync cookies between new and legacy names
            self._process_sisson_migrate(request, response)
            self._process_csrf_migrate(response)

        return response

    def _delete_legacy_session(self, response):
        legacy_session_name = getattr(
            settings, 'LEGACY_SESSION_COOKIE_NAME', 'sessionid')
        response.delete_cookie(
            legacy_session_name,
            path=settings.SESSION_COOKIE_PATH,
            domain=settings.SESSION_COOKIE_DOMAIN,
            samesite=settings.SESSION_COOKIE_SAMESITE,
        )
        LOG.info(f"Deleted legacy session cookie on logout: {legacy_session_name}")

    def _delete_legacy_csrf(self, response):
        legacy_csrf_name = getattr(settings, 'LEGACY_CSRF_COOKIE_NAME', 'csrftoken')
        response.delete_cookie(
            legacy_csrf_name,
            path=settings.CSRF_COOKIE_PATH,
            domain=settings.CSRF_COOKIE_DOMAIN,
            samesite=settings.CSRF_COOKIE_SAMESITE,
        )
        response.delete_cookie(
            settings.CSRF_COOKIE_NAME,
            path=settings.CSRF_COOKIE_PATH,
            domain=settings.CSRF_COOKIE_DOMAIN,
            samesite=settings.CSRF_COOKIE_SAMESITE,
        )
        LOG.info(f"Deleted legacy CSRF cookie on logout: {legacy_csrf_name}")

    def _process_sisson_migrate(self, request, response):
        new_cookie_name = settings.SESSION_COOKIE_NAME
        legacy_cookie_name = settings.LEGACY_SESSION_COOKIE_NAME
        # If new cookie is being set, also set legacy cookie
        if new_cookie_name in response.cookies:
            cookie = response.cookies[new_cookie_name]

            # Extract cookie attributes, handling empty strings and None values
            max_age, expires = self._get_max_age_and_expires(cookie)

            response.set_cookie(
                legacy_cookie_name,
                cookie.value,
                max_age=max_age,
                expires=expires,
                path=cookie.get('path') or settings.SESSION_COOKIE_PATH,
                domain=cookie.get('domain') or settings.SESSION_COOKIE_DOMAIN,
                secure=cookie.get('secure') or settings.SESSION_COOKIE_SECURE,
                httponly=cookie.get('httponly') or settings.SESSION_COOKIE_HTTPONLY,
                samesite=cookie.get('samesite') or settings.SESSION_COOKIE_SAMESITE,
            )
            LOG.info(f"Synced session cookie to legacy name: {legacy_cookie_name}")

    def _process_csrf_migrate(self, response):
        # Handle CSRF cookie compatibility
        new_csrf_name = settings.CSRF_COOKIE_NAME
        legacy_csrf_name = settings.LEGACY_CSRF_COOKIE_NAME

        if new_csrf_name in response.cookies:
            cookie = response.cookies[new_csrf_name]

            # Extract cookie attributes, handling empty strings and None values
            max_age, expires = self._get_max_age_and_expires(cookie)

            response.set_cookie(
                legacy_csrf_name,
                cookie.value,
                max_age=max_age,
                expires=expires,
                path=cookie.get('path') or settings.CSRF_COOKIE_PATH,
                domain=cookie.get('domain') or settings.CSRF_COOKIE_DOMAIN,
                secure=cookie.get('secure') or settings.CSRF_COOKIE_SECURE,
                httponly=cookie.get('httponly') or settings.CSRF_COOKIE_HTTPONLY,
                samesite=cookie.get('samesite') or settings.CSRF_COOKIE_SAMESITE,
            )
            LOG.info(f"Synced CSRF cookie to legacy name: {legacy_csrf_name}")

    def _get_max_age_and_expires(self, cookie):
        max_age = cookie.get('max-age')
        if max_age == '' or max_age is None:
            max_age = None

        expires = cookie.get('expires')
        if expires == '':
            expires = None
        return max_age, expires


class SessionConfigMidddleware(MiddlewareMixin):
    expiry_update_interval = 30

    def _redirect_login(self, request):
        LOG.info("redirect login page")
        if hasattr(request, 'user'):
            response = auth_views.logout(request, settings.LOGIN_URL)
            LOG.info('log out success')
        else:
            response = http.HttpResponseRedirect(settings.LOGIN_URL)
        return response

    def update_user_expiry_to_cache(self, request, last_activity, idle_timeout):
        user_name = request.user.username
        if not cache.get('user_expiry', {}):
            cache.set('user_expiry', {}, None)
        user_expiry = cache.get('user_expiry', {})
        if not user_expiry.get(user_name):
            user_expiry.update({user_name: int(last_activity),
                                'idle_timeout': int(idle_timeout)})
        else:
            user_expiry[user_name] = int(last_activity)
        cache.set('user_expiry', user_expiry, None)
        LOG.info("user expiry is %s after update", user_expiry)
        return user_expiry

    """Middleware class to timeout a session after a specified time period.
    """

    def process_request(self, request):
        if not request.user.is_authenticated:
            return None
        idle_timeout_seconds = getattr(settings, 'IDLE_TIMEOUT', 1) * 60
        user_expiry = cache.get('user_expiry', {})
        user_name = request.user.username
        cur_time = int(time.time())
        if user_name not in user_expiry:
            LOG.warning('%s not exist in user expiry, set now', user_name)
            user_expiry = self.update_user_expiry_to_cache(
                request, cur_time, idle_timeout_seconds)
        last_activity = user_expiry.get(user_name, cur_time)
        idle_time = cur_time - last_activity
        if idle_time > idle_timeout_seconds:
            LOG.info('user %s session expires and will exit, '
                     'current time is %s, last activity time is %s, '
                     'idle time is %s seconds, idle timeout is %s seconds',
                     user_name, cur_time, last_activity, idle_time,
                     idle_timeout_seconds)
            clean_user_cache(request.user.username)
            auth.logout(request)
            response_401 = http.HttpResponse(status=401)
            response_401['X-Horizon-Location'] = settings.LOGIN_URL
            return response_401
        elif idle_time > SessionConfigMidddleware.expiry_update_interval:
            if 'session_time_out' not in request.path_info and \
                    'auth/login' not in request.path_info and \
                    'signout' not in request.path_info and \
                    'healthz' not in request.path_info:
                LOG.info('%s session still in use, will update, request is %s',
                         user_name, request.path_info)
                try:
                    self.update_user_expiry_to_cache(request, cur_time,
                                                     idle_timeout_seconds)
                except Exception as e:
                    LOG.warning('failed to update user expiry cache: %s', e)
            else:
                LOG.info('%s session is expiring, idle %s seconds',
                         user_name, idle_time)
        return None


class HttpHostHeaderAttackMiddleware(MiddlewareMixin):
    """
    The Http host header middleware class.
    """

    def _redirect_login(self, request):
        LOG.info("redirect login page")
        if hasattr(request, 'user'):
            response = auth_views.logout(request, settings.LOGIN_URL)
        else:
            response = http.HttpResponse(status=403)
        return response

    def process_request(self, request):
        request_path = getattr(request, 'path', '')
        if '(HOST)' in request_path:
            LOG.info("request path %s." % request_path)
            LOG.error("invalid request path %s" % request_path)
            return self._redirect_login(request)
        request_get = getattr(request, 'GET', {})
        if request_get:
            for key, value in request_get.items():
                if '(HOST)' in value:
                    LOG.info("request get %s." % request_get)
                    LOG.error("invalid request get %s=%s" % (key, value))
                    return self._redirect_login(request)
        http_host = request.get_host()
        if http_host.startswith("www."):
            LOG.info("request http host %s." % http_host)
            LOG.error("invalid request http host %s" % http_host)
            return self._redirect_login(request)
        server_ips = settings.SERVER_IPS \
            if hasattr(settings, 'SERVER_IPS') else ''
        if not server_ips:
            return None
        LOG.info("server_ips %s." % server_ips)
        if server_ips and http_host not in server_ips.split(","):
            LOG.error("invalid request http host %s, server ips %s" %
                      (http_host, server_ips))
            return self._redirect_login(request)
        return None

    def process_response(self, request, response):
        return response


class HorizonMiddleware(MiddlewareMixin):
    """The main Horizon middleware class. Required for use of Horizon."""

    logout_reason = None
    last_permission_check_time = time.monotonic()
    permission_check_interval = 30

    def _check_has_max_timed_timeout(self, request):
        """Check for session max timeout"""
        has_timed_out = False
        tz = request.session.get('django_timezone')
        if tz:
            timezone.activate(tz)
        timeout = int(getattr(settings, 'MAX_TIMEOUT', 8) * 60 * 60)
        timestamp = int(time.time())
        login_time = request.session.get('login_time', timestamp)
        if (
            hasattr(request, "user")
            and hasattr(request.user, "token")
            and not auth_utils.is_token_valid(request.user.token)
        ):
            # The user was logged in, but his keystone token expired.
            has_timed_out = True
        if (timestamp - login_time) > timeout:
            LOG.info('%s session has reached max timeout, will exit'
                     % request.user.username)
            LOG.info('The time when auto exit is %s' % timestamp)
            LOG.info('The recorded login time is %s' % login_time)
            has_timed_out = True
        return has_timed_out

    def _logout(self, request, login_url=None, message=None):
        """Logout a user and display a logout message."""
        response = auth_views.logout(request, login_url)
        if message is not None:
            self.logout_reason = message
            utils.add_logout_reason(request, response, message)
        return response

    def check_permission(self, request):
        try:
            daisy_token = token_cache.get_daisy_token()
            self._check_user_role(request, daisy_token)
        except (api_exc.NotAuthenticated, api_exc.Forbidden, api_exc.ServerError) as e:
            LOG.warning('daisy token maybe expired, refresh daisy token and '
                        'check user permission again: %s', e)
            daisy_token = token_cache.refresh_daisy_token()
            self._check_user_role(request, daisy_token)

    def _check_user_role(self, request, daisy_token: token_cache.Token):
        if not daisy_token.has_role(token_cache.ROLE_MANAGE_DAISY):
            return
        req_id = request.environ.get('HTTP_X_OPENSTACK_REQUEST_ID', '')
        client = api.keystone.KeystoneClient(global_request_id=req_id)
        # daisy token无效时，get_user_permissions抛NotAuthenticated异常
        # user token无效时，get_user_permissions抛NotFound异常
        permissions = client.get_user_permissions(
            daisy_token.id, request.user.token.id)
        if token_cache.Token(request.user.token.id, permissions). \
                has_role(token_cache.ROLE_MANAGE_DAISY):
            return
        raise api_exc.Forbidden("user does not have role %s" %
                                token_cache.ROLE_MANAGE_DAISY)

    def _time_to_check_permission(self):
        if time.monotonic() - HorizonMiddleware.last_permission_check_time < \
                HorizonMiddleware.permission_check_interval:
            return False
        HorizonMiddleware.last_permission_check_time = time.monotonic()
        return True

    def process_request(self, request):
        """Adds data necessary for Horizon to function to the request."""

        request.horizon = {'dashboard': None,
                           'panel': None,
                           'async_messages': []}
        if not hasattr(request, "user") or not request.user.is_authenticated:
            # proceed no further if the current request is already known
            # not to be authenticated
            # it is CRITICAL to perform this check as early as possible
            # to avoid creating too many sessions
            return None
        if 'session_time_out' in request.path_info and \
                self._time_to_check_permission():
            try:
                self.check_permission(request)
            except (api_exc.Forbidden, api_exc.NotFound) as e:
                logout_msg = "user %s has no access permission" % \
                    request.user.username
                LOG.error("%s: %s", logout_msg, e)
                clean_user_cache(request.user.username)
                auth.logout(request)
                return self._logout(request, request.path, _(logout_msg))
            except Exception as e:
                LOG.warning("unable to check user %s permission: %s",
                            request.user.username, e)

        # Check for session timeout if user is (or was) authenticated.
        if self._check_has_max_timed_timeout(request):
            clean_user_cache(request.user.username)
            return self._logout(request, request.path, _("Session timed out."))

        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            # if the request is Ajax we do not want to proceed, as clients can
            #  1) create pages with constant polling, which can create race
            #     conditions when a page navigation occurs
            #  2) might leave a user seemingly left logged in forever
            #  3) thrashes db backed session engines with tons of changes
            return None
        # If we use cookie-based sessions, check that the cookie size does not
        # reach the max size accepted by common web browsers.
        if settings.SESSION_ENGINE == 'django.contrib.sessions.backends.signed_cookies':
            max_cookie_size = getattr(
                settings, 'SESSION_COOKIE_MAX_SIZE', None)
            session_cookie_name = getattr(
                settings, 'SESSION_COOKIE_NAME', None)
            session_key = request.COOKIES.get(session_cookie_name)
            if max_cookie_size is not None and session_key is not None:
                cookie_size = sum((
                    len(key) + len(value)
                    for key, value in six.iteritems(request.COOKIES)
                ))
                if cookie_size >= max_cookie_size:
                    LOG.error(
                        'Total Cookie size for user_id: %(user_id)s is '
                        '%(cookie_size)sB >= %(max_cookie_size)sB. '
                        'You need to configure file-based or database-backed '
                        'sessions instead of cookie-based sessions: '
                        'http://docs.openstack.org/developer/horizon/topics/'
                        'deployment.html#session-storage'
                        % {
                            'user_id': request.session.get(
                                'user_id', 'Unknown'),
                            'cookie_size': cookie_size,
                            'max_cookie_size': max_cookie_size,
                        }
                    )
        # We have a valid session, so we set the timestamp

    def process_exception(self, request, exception):
        """Catches internal Horizon exception classes such as NotAuthorized,
        NotFound and Http302 and handles them gracefully.
        """
        if isinstance(exception, (exceptions.NotAuthorized,
                                  exceptions.NotAuthenticated)):
            auth_url = settings.LOGIN_URL
            clean_user_cache(request.user.username)
            auth.logout(request)
            response_401 = http.HttpResponse(status=401)
            response_401['X-Horizon-Location'] = auth_url
            return response_401

        # If an internal "NotFound" error gets this far, return a real 404.
        if isinstance(exception, exceptions.NotFound):
            raise http.Http404(exception)

        if isinstance(exception, exceptions.Http302):
            # TODO(gabriel): Find a way to display an appropriate message to
            # the user *on* the login form...
            return shortcuts.redirect(exception.location)
        if isinstance(exception, exceptions.BadRequest):
            # TODO(gabriel): Find a way to display an appropriate message to
            # the user *on* the login form...
            return http.HttpResponse('params invalid', status=400)

    def process_response(self, request, response):
        """Convert HttpResponseRedirect to HttpResponse if request is via ajax
        to allow ajax request to redirect url
        """
        is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        if is_ajax and hasattr(request, 'horizon'):
            queued_msgs = request.horizon['async_messages']
            if type(response) is http.HttpResponseRedirect:
                # Drop our messages back into the session as per usual so they
                # don't disappear during the redirect. Not that we explicitly
                # use django's messages methods here.
                for tag, message, extra_tags in queued_msgs:
                    getattr(django_messages, tag)(request, message, extra_tags)
                if response['location'].startswith(settings.LOGOUT_URL):
                    redirect_response = http.HttpResponse(status=401)
                    # This header is used for handling the logout in JS
                    redirect_response['logout'] = True
                    if self.logout_reason is not None:
                        utils.add_logout_reason(
                            request, redirect_response, self.logout_reason)
                else:
                    redirect_response = http.HttpResponse()
                # Use a set while checking if we want a cookie's attributes
                # copied
                cookie_keys = set(('max_age', 'expires', 'path', 'domain',
                                   'secure', 'httponly', 'logout_reason'))
                # Copy cookies from HttpResponseRedirect towards HttpResponse
                for cookie_name, cookie in six.iteritems(response.cookies):
                    cookie_kwargs = dict((
                        (key, value) for key, value in six.iteritems(cookie)
                        if key in cookie_keys and value
                    ))
                    redirect_response.set_cookie(
                        cookie_name, cookie.value, **cookie_kwargs)
                redirect_response['X-Horizon-Location'] = response['location']
                return redirect_response
            if queued_msgs:
                # TODO(gabriel): When we have an async connection to the
                # client (e.g. websockets) this should be pushed to the
                # socket queue rather than being sent via a header.
                # The header method has notable drawbacks (length limits,
                # etc.) and is not meant as a long-term solution.
                response['X-Horizon-Messages'] = json.dumps(queued_msgs)
        else:
            if request.get_full_path().startswith(settings.LOGOUT_URL):
                for cookie_name, cookie in six.iteritems(response.cookies):
                    LOG.info("cookie_name %s, cookie %s"
                             % (cookie_name, cookie))
        return response


class CsrfMiddleware(CsrfViewMiddleware):
    def process_request(self, request):
        request.META.pop('HTTP_ORIGIN', None)
        self.from_gateway(request)
        super().process_request(request)

    def from_gateway(self, request):
        gateway_host = request.META.get('HTTP_GATEWAY_HOST')
        if gateway_host:
            request.META['HTTP_HOST'] = gateway_host

    def process_view(self, request, callback, callback_args, callback_kwargs):
        if self.is_static_url(request):
            return None
        if getattr(callback, 'csrf_exempt', False):
            return None
        if self.is_get_req(request):
            if not check_csrf(request):
                return self._reject(request, "bad token")
            else:
                return self._accept(request)
        else:
            return super().process_view(request,
                                        callback,
                                        callback_args, callback_kwargs)

    def is_get_req(self, request):
        return request.method in ('GET', 'HEAD', 'OPTIONS', 'TRACE')

    def is_static_url(self, request):
        path = getattr(request, 'path', '')
        return path in ['/dashboard',
                        '/dashboard/',
                        '/dashboard/environment/',
                        '/dashboard/auth/login/']
