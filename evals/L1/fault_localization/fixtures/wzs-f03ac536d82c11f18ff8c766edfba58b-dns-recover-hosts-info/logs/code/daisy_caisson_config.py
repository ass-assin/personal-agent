# Source repo: code-for-dev/daisy
# Source path: code/daisy/paas_lcm/api/backends/caisson/config.py
# Source commit: 1c552edce7
# Excerpt: lines 590-608, 696-749
        if (self.action == 'recover'
                and not self.base_role_operation
                and role_name in AGENT_ROLES):
            hosts = db_api.column_hosts_get(
                self.req.context, 'id,name,node_type,mark_replace')
            ctr_hosts_name = [
                h['name'] for h in hosts
                if ('caisson_node' in h['node_type'] and h['mark_replace'] != 1)]
            ctr_hosts_name = list(set(ctr_hosts_name))
            param_json['hosts']['destination'] = ctr_hosts_name
            param_json[role_name]['hosts'] = ctr_hosts_name
            hosts_detail_dict, hosts_template_dict = \
                paas_cmn.generate_hosts_detail_and_template(
                    self.req, self.backend_cluster_id,
                    [h['id'] for h in hosts if h['mark_replace'] != 1])
            param_json["hosts_info"] = {
                hosts_detail_dict[host_id]['name']: item for
                host_id, item in hosts_template_dict.items()
            }
    def add_dns_domain_config(self, param_json):
        '''
        useful when configuring dns to activate roles
        '''
        dns_items = []
        provider_role = self.roles_detail.get('provider')
        if not provider_role:
            provider_role = self.db_api.get_role_detail_by_name(
                self.req.context, 'provider') or {}
        daisy_vip = CONF.bind_host
        dns_items.extend(self.get_hosts_dns_items())
        dns_items.append({'is_float': True, 'hostname': "internal-vip",
                          'ip': self.vips_info['internal_vip']})
        LOG.info('provider_role: %s' % provider_role)
        if provider_role.get('vip'):
            dns_items.append({'is_float': True,
                              'ip': provider_role.get('vip', ''),
                              'hostname': "provider-ip"})
        dns_items.append({'is_float': True, 'ip': daisy_vip,
                          'hostname': "daisy-vip"})
        dns_items.append({'is_float': True, 'ip': daisy_vip,
                          'hostname': "daisy_vip"})
        dns_items.append({'is_float': True, 'hostname': "route-vip",
                          'ip': self.vips_info['internal_vip']})
        param_json["dns_items"] = dns_items

    def get_hosts_dns_items(self):
        if self.action == 'recover' and not self.base_role_operation:
            return self.get_recover_hosts_dns_items()

        dns_items = []
        for host_id, host_info in self.hosts_detail_dict.items():
            host_ip = self.hosts_template_dict[host_id]['ip']
            dns_items.append({'is_float': False, 'ip': host_ip,
                              'hostname': host_info['name']})
        return dns_items

    def get_recover_hosts_dns_items(self):
        columns = "id,name,interfaces"
        hosts = db_api.column_hosts_get(self.req.context, columns)
        hosts_name_to_ip = {}
        for host in hosts:
            try:
                host_ip = paas_cmn.get_management_ip(host)
                hosts_name_to_ip[host['name']] = host_ip
            except Exception as e:
                LOG.warning('get host ip by interface failed: %s' % e)
                continue
        dns_items = [
            {
                'is_float': False, 'ip': host_ip,
                'hostname': host_name
            } for host_name, host_ip in hosts_name_to_ip.items()]
        return dns_items
