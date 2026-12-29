    method: str
    url: urlparse.ParseResult
    body: Any = None
    headers: dict | None = None
    use_ssl: bool | None = None


    @handle_redirects
    @retry(retry_on_exception=_retry_on_connectimeout, wait_fixed=5000,
           stop_max_attempt_number=3)
    def _do_request(self, method, url, body, headers, use_ssl=None):
        return self._do_request_without_retry(method, url, body, headers, use_ssl)
    def _execute_http_request(
            self, request: HttpRequest) -> httplib.HTTPResponse:
        path = self.parse_url_path(request.url)

        try:
            connection_type = self.get_connection_type(
                use_ssl=request.use_ssl)
            headers = self._encode_headers(request.headers or {})
            headers.update(osprofiler.web.get_trace_id_headers())

            self.complete_headers_auth_token(headers)
            self.connect_kwargs = self.get_connect_kwargs(
                use_ssl=request.use_ssl)
            c = connection_type(request.url.hostname, request.url.port,
                                **self.connect_kwargs)

            self.execute_request(c, path, request.method, request.body,
                                 headers)
            return c.getresponse()
        except ssl.SSLError as e:
            raise exception.SSLError(f"{self._join_host_port()} {e}")
        except socket.error as e:
            raise exception.ClientConnectionError(f"{self._join_host_port()} {e}")
        except IOError as e:
            raise exception.ClientIOError(f"{self._join_host_port()} {e}")
