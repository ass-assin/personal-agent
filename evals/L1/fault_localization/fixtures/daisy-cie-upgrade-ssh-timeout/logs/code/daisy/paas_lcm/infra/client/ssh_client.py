def _execute(self, cmd, timeout, sensitive_parts, print_cmd, user_input):
    attempt = 0
    while attempt < self.max_retries:
        start_time = _monotonic()
        try:
            result = self.executor.execute_command(
                cmd, timeout=timeout, user_input=user_input)
            ...
        except paramiko.ssh_exception.AuthenticationException as e:
            elapsed_sec = _monotonic() - start_time
            if "Authentication failed." in str(e):
                ...
                raise Exception(msg)
            LOG.warning("{} authentication failed {}, elapsed {:.3f}s".format(
                self.account['ip'], e, elapsed_sec))
            attempt += 1
            if attempt < self.max_retries:
                time.sleep(self.RETRY_DELAY)
        except Exception as e:
            elapsed_sec = _monotonic() - start_time
            self._handle_execution_error(e, print_cmd, sensitive_parts, elapsed_sec)
            attempt += 1
            if attempt < self.max_retries:
                time.sleep(self.RETRY_DELAY)
    raise Exception("Max retries reached for {}. Aborting.".format(
        self.account['ip']))
