    def _execute(self, hosts: list[Host]) -> None:
        try:
            self.update_hosts_progress(1, "start include node")
            self.prepare(hosts)
            salt = random.random()
            for host in hosts:
                devent.daisyeventlet.push_work(
                    target=self._execute_steps_on_host,
                    args=(host,), salt=salt)
            res = devent.daisyeventlet.registry_callback(
                target=self._execute_steps_on_host, salt=salt)
            devent.daisyeventlet.start()
            res.wait()

            self.update_progress()
            if self.total_progress and self.total_progress.is_failed():
                LOG.error("include node failed: %s", self.total_progress.messages)
                return
            operating_hosts = self.filter_operating_hosts(hosts)
            self.post(operating_hosts)
            self.update_operating_hosts_progress(100, "include node completed")
        except Exception as e:
            LOG.error(f"include node operation failed: {e}")
            self.set_hosts_progress_failed(f"include node failed: {e}")
            raise

    def format_discover_data(self, discover_data: dict,
                             host: Host) -> dict:
        interfaces = discover_data.get('interfaces', {})
        daisy_drivers = discover_data.get('daisy_drivers', {})
        ovs_bond_interfaces = self.format_ovs_bond_interfaces(daisy_drivers)
        format_interface_list = self.format_interface_info(
            {**interfaces, **ovs_bond_interfaces}, host)
        architecture = discover_data.get('architecture')
        arch = constant.ARCH_MAPPING.get(architecture, '') if architecture else ''
        if not arch:
            msg = "parse discover data architecture %s failed" % architecture
            LOG.error(msg)
            raise Exception(msg)
        LOG.info("discover data info %s" % arch)
