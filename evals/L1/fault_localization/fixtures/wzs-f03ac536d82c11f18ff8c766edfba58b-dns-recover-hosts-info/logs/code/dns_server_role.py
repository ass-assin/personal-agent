# Source repo: code-for-dev/config
# Source path: caisson_roles/roles/dns_server/role.py
# Source commit: b08d1c84
# Excerpt: lines 48-89, 179-217
    def create_dns_resolv_file(self, obj, ansible_json_file, action='activate'):
        ansible_dict = copy.deepcopy(obj)

        # get dns server hostname/ip/number
        dns_server_hosts = ansible_dict.get('hosts', {}).get('destination', [])
        dns_server_ips = [
            ansible_dict.get('hosts_info', {}).get(host, {})
            .get('ip') for host in dns_server_hosts
        ]
        dns_server_number = len(dns_server_ips)
        # get dns client hostname
        dns_client_hosts = [
           item.get('hostname')
           for item in ansible_dict.get('dns_items')
           if item.get('is_float') is False or item.get('is_float') == "false"
        ]
        # init resolv set
        resolv_info = {}
        client_index = 0
        for host in dns_client_hosts:
            ip_index = 0
            resolv_info[host] = [0]*dns_server_number
            while ip_index < dns_server_number:
                # resolv configuration for dns server itself
                if host in dns_server_hosts:
                    host_ip = ansible_dict.get('hosts_info', {}).get(host, {}).get('ip')
                    sub_dns_server_ips = [ip for ip in dns_server_ips if ip != host_ip]
                    resolv_info[host][ip_index] = host_ip if ip_index == 0 \
                        else \
                        sub_dns_server_ips[
                            (ip_index + client_index) % (dns_server_number - 1)
                        ]
                    ip_index = ip_index + 1
                    continue
                # resolv configuration for others
                resolv_info[host][ip_index] = \
                    dns_server_ips[(ip_index + client_index) % dns_server_number]
                ip_index = ip_index + 1
            client_index = client_index + 1

        ansible_dict['resolv_info'] = resolv_info
        write_json_file(ansible_dict, ansible_json_file)
    def recover(self, obj, action="recover"):
        """Recover dns_server

        :param action: valid value are: recover
        """
        self.extra_options = copy.deepcopy(obj)
        self.progress = 60 if action == "migrate" else 10
        self.status.write_status("init", self.progress,
                                 "begin to %s %s" % (action, self.name),
                                 [], self.timeout)
        self.extra_options.update({"action": "recover"})

        self.create_dns_resolv_file(self.extra_options, self.dns_server_json,
                                    action='recover')

        self.progress = 80 if action == "migrate" else 30
        self.status.write_status("operating", self.progress,
                                 "%s %s" % (action, self.name),
                                 [], self.timeout)
        tags = "init,%s,update_dns_on_ctrl_hosts" % obj["role_name"]
        status_code = self.do_config(self.dns_server_json, tags,
                                     time_out=self.timeout)
        if status_code != 0:
            # may be not necessary to get failed hosts
            failed_hosts = self.query_config()
            self.status.write_status(
                "operate-failed",
                self.progress,
                "%s %s failed for %s" % (action, self.name, failed_hosts),
                [],
                self.timeout
            )
            msg = "recover %s failed on %s" % (self.name, failed_hosts)
            raise Exception(msg)
        else:
            self.progress = 100
            self.status.write_status("complete", self.progress,
                                     "%s %s successfully" % (action, self.name),
                                     [], self.timeout)
