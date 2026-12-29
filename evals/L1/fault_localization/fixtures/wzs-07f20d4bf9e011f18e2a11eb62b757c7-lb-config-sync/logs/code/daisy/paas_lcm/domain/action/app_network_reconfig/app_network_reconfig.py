    def get_nets_config(self):
        try:
            template_data = self.client.get_app_network_template()
            self._create_reconfig_backup_dir(self.reconfig_file_path)
            template_file = \
                self.reconfig_file_path + APP_NETWORK_TEMPLATE
            with open(template_file, 'wb') as fp:
                fp.write(template_data)
            self._cp_template_to_reconfig_backup_dir(template_file)
            msg = 'Download app network template succeed!'
            LOG.info(msg)
            return True
        except Exception as e:
            msg = 'Download app network template failed: %s' % e
            LOG.error(msg)
            raise Exception("%s" % e)
