    def check_before_paas_destroy(self):
        msg = 'checking before paas destroy passed'
        if not self.should_destroy():
            return msg
        paas_uuid = get_paas_uuid(self.req.context)
        if not paas_uuid:
            LOG.info('paas uuid not found, no need to destroy')
            return msg
        res = self.check_before_destroy_with_cosmos(paas_uuid)
        LOG.info("checking before destroy with cosmos returned %s", res)
        return msg

    def should_destroy(self):
        cluster_config = db_api.get_cluster_config(self.req.context,
                                                   self.cluster_id)
        deploy_progress = cluster_config.get('deploy_progress')
        if not deploy_progress or deploy_progress.get('status') != 'complete':
            LOG.info("cluster not deployed, no need to destroy it")
            return False
        return True

    def check_before_destroy_with_cosmos(self, paas_uuid):
        cosmos_client = self.prepare_cosmos_client()
        return cosmos_client.check_before_destroy(paas_uuid)
