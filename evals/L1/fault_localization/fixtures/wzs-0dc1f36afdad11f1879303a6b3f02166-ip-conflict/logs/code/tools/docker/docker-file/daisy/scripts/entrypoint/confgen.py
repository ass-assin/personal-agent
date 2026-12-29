def set_daisy_bind_host(session, daisy_api_conf, base_config):
    daisy_management_ip = base_config.get('DEFAULT', 'daisy_management_ip')
    internal_ip = daisy_management_ip
    hosts = session.execute(
        "select id,name,node_type from hosts where string_to_array(node_type, ',') "
        "&& array['PaaSController', 'caisson_node'];").fetchall()
    if len(hosts) == 1:
        bind_host = daisy_management_ip
    else:
        daisy_mgnt_vip = session.execute(
            "select vips.vip from vips join roles on vips.role_id=roles.id "
            "where roles.name='daisy';").fetchall()
        LOG.info(f'daisy vip is {daisy_mgnt_vip[0][0]}, set vip to '
                 'daisy bind host directly')
        bind_host = daisy_mgnt_vip[0][0]
        internal_ip = bind_host
    if is_launch_on_demand_enabled(session):
        bind_host = '127.0.0.1' if netaddr.IPAddress(daisy_management_ip).version == 4 else '::1'
    daisy_api_conf.set('DEFAULT', 'bind_host', bind_host)
    daisy_api_conf.set('DEFAULT', 'internal_ip', internal_ip)
