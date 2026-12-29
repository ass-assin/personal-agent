def update_silence_status(task_id):
    task_info = db_api.get_task_info(None, task_id)
    LOG.info(f'current silence_status: {task_info["silence_status"]}')
    db_api.update_task_info(None, task_id, {'silence_status': 'complete'})
    LOG.info('update silence_status to complete done')
