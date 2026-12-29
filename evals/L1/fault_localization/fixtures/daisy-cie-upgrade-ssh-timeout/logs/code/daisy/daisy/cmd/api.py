def wait_vip_or_addr_any(daisy_vip=None):
    daisy_vip = daisy_vip or cfg.CONF.bind_host
    cnt = 0
    is_ip = False
    while cnt < 120:
        if "0.0.0.0" == daisy_vip or "::" == daisy_vip:
            LOG.info("wait_vip_or_any: We are in NonHA mode")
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
