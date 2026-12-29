    def check_before_paas_destroy(req, cluster_id, body=None):
        try:
            meta = {"cluster_id": cluster_id}
            api_driver = API()
            message = api_driver.check_before_paas_destroy(req, meta)
            return {"message": message}
        except exception.Invalid as e:
            msg = 'paas destroy pre check failed: %s' \
                  % utils.exception_to_str(e)
            LOG.error(msg)
            raise HTTPBadRequest(msg)
        except Exception as e:
            msg = 'paas destroy pre check failed: %s' \
                  % utils.exception_to_str(e)
            LOG.error(msg)
            raise HTTPServerError(msg)
    # Ended by AICoder, pid:58b1b0d14119df71438109b35019953791253738
