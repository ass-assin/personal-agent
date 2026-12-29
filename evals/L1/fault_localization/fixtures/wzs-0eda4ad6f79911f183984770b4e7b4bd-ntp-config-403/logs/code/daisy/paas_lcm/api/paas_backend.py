def check_global_status(self, paasclient, conf_version, target,
                        timeout=180, interval=5):
    time_cnt = 0
    if not conf_version:
        return
    while True:
        tree_timeout = 0
        configs_status = paasclient.get_global_status()
        for config_status in configs_status.get('subtrees', []):
            if config_status.get("treeKeyPath", "") != "status_" + target:
                continue
            tree_timeout = int(config_status.get('items', {}).
                               get('config_timeout_limit', timeout))
            if int(conf_version) > int(config_status.get('items', {}).
                                       get('x-app-conf-version', 0)):
                continue
            if int(config_status.get('items', {}).get('status_code')) != 0:
                raise Exception('paas config conf_version:%s, failed:%s' % ...)
            return
        time_used = time_cnt * interval
        tree_timeout = tree_timeout or timeout
        if time_used > tree_timeout:
            raise Exception('out of time, paas config conf_version:%s, failed:%s' % ...)
        time_cnt += 1
        time.sleep(interval)


def update_paas_tree_config(self, req, meta):
    if not is_ntp_meta_legal(meta):
        raise exc.HTTPBadRequest(explanation="ntp config error")
    try:
        ...
        system_mode.validate_paas_system_mode(req)
        paas_client = PaaSClient()
        update_res = paas_client.update_tree_config(meta)
        conf_version = update_res.getheader("x-app-conf-version")
        task.update_and_publish_task(req, progress=60)
        for target in meta:
            self.check_global_status(paas_client, conf_version, target)
        task.status = 'success'
        task.update_and_publish_task(req, progress=100)
        return meta
    except Exception as e:
        msg = "update paas config %s failed:%s" % (meta, e)
        LOG.error(msg)
        task.status = 'failed'
        task.messages = "update config failed"
        task.update_and_publish_task(req, progress=20)
        raise exc.HTTPForbidden(explanation="update config failed")
