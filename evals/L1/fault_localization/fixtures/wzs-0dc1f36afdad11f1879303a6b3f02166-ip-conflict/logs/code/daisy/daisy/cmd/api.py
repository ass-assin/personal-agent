def is_master_node():
    ...
    daisy_vip = db_api.vips_get(req.context, {
        'role_id': role_detail['id'],
        'network_id': default_network_id})[0]['vip']
    LOG.info('get daisy_vip: %s' % daisy_vip)
    return wait_vip_or_addr_any(daisy_vip)


def wait_vip_or_addr_any(daisy_vip=None):
    daisy_vip = daisy_vip or cfg.CONF.bind_host
    cnt = 0
    is_ip = False
    while cnt < 120:
        if "0.0.0.0" == daisy_vip or "::" == daisy_vip:
            is_ip = True
        if utils.is_ip_in_localhost(daisy_vip):
            LOG.info("wait_vip_or_any: We've got bind_host")
            is_ip = True
        if is_ip:
            return True
        LOG.info("wait_vip_or_any: Still waiting...")
        time.sleep(TIME_WAIT_NEXT_IP_CHECK_LOOP)
        cnt += 1
    LOG.info("wait_vip_or_any: Timeout")
    return False


def wait_master_up():
    while True:
        try:
            LOG.info("wait master daisy-api up...")
            daisy_client.get_v2_client().global_config.list()
            break
        except Exception as err:
            LOG.warning("wait master daisy-api up err: %s, retrying..." % err)
        time.sleep(10)
