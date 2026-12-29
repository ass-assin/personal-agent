    def reconfig_networks(self, reconfig_data):
        LOG.info("network reconfig data: %s", reconfig_data)
        if self._has_net(reconfig_data, 'net_iapi'):
            NetIapiReconfig(self.req, self.task_id).reconfig_networks(reconfig_data)
        if self._is_underlay(reconfig_data) and self._has_net(reconfig_data, 'net_om'):
            NetOmReconfig(self.req, self.task_id).reconfig_networks(reconfig_data)

    def _has_net(self, reconfig_data, net_name):
        for net in reconfig_data['networks']:
            if net.get('name', '') == net_name:
                return True
        return False
