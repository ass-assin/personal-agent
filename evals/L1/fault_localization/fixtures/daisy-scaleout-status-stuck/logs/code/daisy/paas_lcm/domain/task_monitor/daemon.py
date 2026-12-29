import threading


class TaskMonitor:
    def recycle_processing_tasks(self):
        tasks = self.db_api.task_get_all(
            self.req.context,
            filters={'deleted': False, 'status': 'processing'})
        if not tasks:
            return
        threads = []
        for task in tasks:
            task_info = self.db_api.get_task_info(self.req.context, task['id'])
            flow_enabled = task_info.get('add_info', {}).get('flow_enabled')
            if task['type'] not in register.recyclers and not flow_enabled:
                LOG.info(
                    f"{task['type']} task {task['id']} is not flow enabled and"
                    f" don't have recycle function, skip recycle")
                continue
            timeout = self.task_timeout_dict.get(task['type'], self.timeout)
            is_timeout = self.is_task_timeout(task, task_info, flow_enabled, timeout)
            if is_timeout:
                LOG.info("task %s is timeout for %s seconds" % (task['id'], timeout))
                recycle_func = register.recyclers.get(
                    task['type'], default_recycle_func)
                if flow_enabled:
                    recycle_func = default_recycle_func
                LOG.info("start recycle task %s, func is %s" % (
                    task['name'], recycle_func))
                t = threading.Thread(
                    target=recycle_func, args=(self.req, self.db_api, task))
                t.start()
                threads.append(t)
        for t in threads:
            t.join()
