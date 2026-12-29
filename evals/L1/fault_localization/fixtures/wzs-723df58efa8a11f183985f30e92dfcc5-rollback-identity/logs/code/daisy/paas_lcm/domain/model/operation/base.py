def _send_log(self, message, level=constant.LOG_LEVEL_INFO):
    if self.report_log and self.task_id:
        BaseInfoSender(self.task_id, message, level=level).send_log()


def update_progress(self):
    hosts_ps = copy.deepcopy(self.hosts_progress)
    total_progress = self.get_total_progress(hosts_ps)
    level = constant.LOG_LEVEL_INFO
    if total_progress.is_failed():
        level = constant.LOG_LEVEL_ERROR
    if self.name in ["OpenpaletteUpgrade", "OpenpaletteRollback"]:
        msg = (
            f'{self}: progress:{total_progress.progress}%, '
            f'{total_progress.messages}'
        )
    else:
        msg = f'{self}: {total_progress.messages}'
    self._send_log(msg, level=level)
    self.queue.put((self.name, copy.deepcopy(total_progress), hosts_ps))


def get_total_progress(self, hosts_progress: dict[str, OperationProgress]) -> OperationProgress:
    total_progress = self._get_operation_progress()
    op_host_progress = [progress for progress in hosts_progress.values()]
    if len(op_host_progress) == 0:
        total_progress.update_progress(100, f"{self} execute success")
        return total_progress
    progress = sum(ds.progress for ds in op_host_progress) // len(op_host_progress)
    operating_count = sum(1 for ds in op_host_progress if ds.is_operating())
    success_count = sum(1 for ds in op_host_progress if ds.is_completed())
    failed_count = len(op_host_progress) - success_count - operating_count
    msg = (f"total {len(op_host_progress)}, "
           f"operating {operating_count}, "
           f"success {success_count}, "
           f"failed {failed_count}")
    total_progress.update_progress(progress, msg)
    if failed_count and operating_count == 0:
        total_progress.set_failed('operation failed')
    return total_progress
