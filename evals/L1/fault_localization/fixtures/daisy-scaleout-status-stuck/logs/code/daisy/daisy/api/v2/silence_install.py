from threading import Thread


class SilenceInstallController:
    def install_run(self, req: Request, install_meta: dict) -> dict:
        self._enforce(req, 'install_run')
        task_id = install_meta.get('task_id')
        if not task_id:
            raise wsgi.http_err(HTTPStatus.BAD_REQUEST, "task id is required")
        task_info = self._get_task(req, task_id)
        if task_info['type'] == constant.SCALE_OUT:
            return ScaleOutService().execute_scale_out_flow(
                req, task_id, 'scale_out', install_meta)
        silence_install_obj = SilenceInstallTask()
        silence_install_thread = Thread(target=silence_install_obj.run, args=(
            self.db_api, req, task_id, task_info, install_meta))
