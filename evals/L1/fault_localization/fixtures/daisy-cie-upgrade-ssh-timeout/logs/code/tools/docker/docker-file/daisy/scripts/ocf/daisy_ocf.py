def kill_specify_running_process(kill_condition_func):
    current_pid = psutil.Process().pid
    for proc in psutil.process_iter():
        if proc.pid == current_pid:
            continue
        cmdline = ' '.join(proc.cmdline())
        if kill_condition_func(cmdline) is False:
            continue
        try:
            proc.kill()
        except Exception as err:
            LOG.waring('kill ocf running process %s(%s) with err: %s' % ...)
        LOG.info('kill ocf running process %s(%s) successfully' % ...)


def demote():
    LOG.info('kill all ocf running process before demote')
    kill_all_running_process()
    LOG.info('demote successfully')
