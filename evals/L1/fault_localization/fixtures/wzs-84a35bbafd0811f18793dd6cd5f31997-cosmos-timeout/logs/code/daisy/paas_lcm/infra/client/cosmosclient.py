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
            'url': '/api/v1/paas/{paas_uuid}/cfg/updating'
        },
        'check_before_destroy': {
            'method': 'POST',
            'url': '/api/v1/paas/{paas_uuid}/deletion/before-checking'
        },
        'destroy': {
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
    def check_before_destroy(self, paas_uuid):
        res = self.do_request_ex('check_before_destroy',
                                 {'paas_uuid': paas_uuid})
        return jsonutils.loads(res) if res else {}
