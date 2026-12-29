# Excerpt: daisy/paas_lcm/domain/model/operation/one_click_scale_out/pxe_discover.py (PxeDiscoverOperation._execute, lines 150-177)
def _execute(self, hosts: list[Host]) -> None:
    try:
        self.prepare()
        self.recycle_unused_ip()
        self.update_hosts_progress(1, "start pxe discover")
        self.start_pxe_service()
        self.update_hosts_progress(10, "start pxe server success")
        salt = random.random()
        for host in hosts:
            devent.daisyeventlet.push_work(
                target=self.discover_host, args=(host,), salt=salt)
        res = devent.daisyeventlet.registry_callback(
            target=self.discover_host, salt=salt)
        devent.daisyeventlet.start()
        res.wait()
        total_progress = self.get_total_progress(self.hosts_progress)
        LOG.info(f"pxe discover total progress: {total_progress}")
        if total_progress.status == constant.STATUS_OPERATE_FAILED:
            return
        # pxe发现主机可能部分成功部分失败，对成功的主机写assigned_ip
        self.assigned_ip_for_node()
        self.update_operating_hosts_progress(100, "pxe discover success")
    except Exception as e:
        msg = f'pxe discover failed: {e}'
        LOG.exception(msg)
        self.set_hosts_progress_failed(msg)
        raise
