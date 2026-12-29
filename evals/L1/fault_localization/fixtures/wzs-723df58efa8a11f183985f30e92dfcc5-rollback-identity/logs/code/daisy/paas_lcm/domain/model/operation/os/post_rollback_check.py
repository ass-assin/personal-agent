def _exe_identity_check(self, host: Host):
    if not host.host_extra_info:
        msg = 'This host does not have extra info, maybe os backup is not executed'
        LOG.error(msg)
        return False
    identity_id = host.host_extra_info.identity_id
    get_identity_id_cmd = '/usr/bin/sysback-tools getinfo'
    res = host.ssh_execute_check_out(get_identity_id_cmd)
    LOG.info(f'host {host.id} identity id {res.rstrip()}, backup id {identity_id}')
    return res.rstrip() == identity_id
