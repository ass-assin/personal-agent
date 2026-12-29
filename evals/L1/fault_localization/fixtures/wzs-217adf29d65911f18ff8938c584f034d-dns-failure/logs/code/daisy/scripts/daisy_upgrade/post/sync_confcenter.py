# Excerpt: tools/docker/docker-file/daisy/scripts/daisy_upgrade/post/sync_confcenter.py
def sync_daisy_version_to_confcenter(context):
    daisy_version = getattr(context, 'daisy_version', '')
    version_id = getattr(context, 'version_id', '')
    global_config = db_api.global_config_get(context)
    tcf_scenario_id = global_config['tcf_scenario_id']
    if tcf_scenario_id != '2':
        LOG.info(f"not scenario 2, skip sync daisy version to confcenter")
        return
    version_info = get_version_info(daisy_version, version_id)
    client = get_assembler_client()
    try:
        global_version_info = client.get_global_version_info()
    except daisy_exception.NotFound:
        LOG.warning("global_version_info not found, skip sync to confcenter")
        return
