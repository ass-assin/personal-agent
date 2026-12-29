from daisy import constant


def recycle_timeout_silence_task(req, db_api, task):
    task_info = db_api.get_task_info(req.context, task['id'])
    silence_status = task_info.get("silence_status")
    if silence_status in [constant.STATUS_PROCESSING,
                          constant.STATUS_CONTINUED]:
        db_api.update_task_info(
            req.context, task['id'],
            {'silence_status': constant.STATUS_FAILED})
        LOG.info('set silence status from processing to failed for '
                 'task %s' % task['id'])
