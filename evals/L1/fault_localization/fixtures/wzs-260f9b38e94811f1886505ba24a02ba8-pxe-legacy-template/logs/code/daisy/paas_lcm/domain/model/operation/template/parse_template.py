# Snippet extracted from daisy/paas_lcm/domain/model/operation/template/parse_template.py
# Partial file: deployed v7.0_rel-era parse_template excerpt matching the traceback in the API log.
# The deployed parse_template.py line 376 calls _check_node_ssh from _determine_os_status.

    def _determine_os_status(self, node: NodeConfig) -> str:
        if node.is_daisy_deploy_os():
            return "init"
        else:
            self._check_node_ssh(node)
            return "active"

    def _check_node_ssh(self, node: NodeConfig) -> None:
        LOG.info('check node %s ssh', node.get_name())
        try:
            h = Host({
                'id': '',
                'name': node.get_name(),
                'mgnt_ip': node.get_ip(self.ctx),
                'root_user': api_cmn.get_default_user(),
                'root_pwd': utils.aes_encrypt(api_cmn.get_default_pwd()),
            })
            h.check_can_ssh()
        except Exception as e:
            msg = f'ssh login node {node.get_name()} as user {h.user} failed'
            LOG.exception('%s: %s', msg, e)
            raise OpErr(msg) from None
