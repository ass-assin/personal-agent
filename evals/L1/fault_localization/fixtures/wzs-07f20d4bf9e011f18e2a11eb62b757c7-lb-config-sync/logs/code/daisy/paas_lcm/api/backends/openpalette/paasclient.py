    def get_slb_network_template(self):
        url = '/inetmanager/v1/tenants/admin/inetservices/slb/modify_exnet'
        res = self.do_request('GET', url, content_type='text/html',
                              accept_type='text/html')
        return res.read()
