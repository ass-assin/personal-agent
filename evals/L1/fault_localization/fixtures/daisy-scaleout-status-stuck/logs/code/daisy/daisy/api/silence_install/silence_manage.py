class SilenceManage:
    # ... synchronization and step execution omitted ...
    def _execute(self):
        start_time = time.time()
        # ... scale out steps ...
        silence_cmn.set_silence_status(self.req, self.task_id, "complete")
        if self.cluster_type in ['OpenPalette', 'TECS']:
            update_status_scripts = '/var/lib/daisy/tecs/update_silence_status.py'
            cmd = f'python3 {update_status_scripts} {self.task_id}'
            utils.subprocess_check_output(cmd)
        silence_cmn.update_silence_hosts_success_progress(self.req,
                                                          self.task_id,
                                                          self.steps[-1])
        daisy_cmn.cluster_list_delete(self.task_id)
        msg = "All steps are completed"
        LOG.info(msg)
        self.sender.send_info_log(msg)
        LOG.info("Performance Log,silence install,success,%.3f,%.3f",
                 time.time(), time.time() - start_time)
