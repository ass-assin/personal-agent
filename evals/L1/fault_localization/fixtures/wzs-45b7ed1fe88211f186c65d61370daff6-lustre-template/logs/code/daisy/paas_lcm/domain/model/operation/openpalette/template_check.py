# Snippet extracted from daisy/paas_lcm/domain/model/operation/openpalette/template_check.py
# Partial file: TemplateCheckOperation methods relevant to the template_check action.


class TemplateCheckOperation:
    def _execute(self, action_q, hosts):
        self.update_cluster_progress(action_q, hosts, self.result)
        response = self._call_cosmos_check()
        self.update_cluster_progress(action_q, hosts, {
            'progress': 10, 'messages': 'call cosmos api successfully'})
        result = self._wait_query_finished(
            action_q, response.get("timeout", 1800), hosts)
        self.update_cluster_progress(action_q, hosts, {'status': result['status']})

    def _get_paas_template_reader(self):
        template_info = self.task.get_add_info().get('template_info', {})
        template_name = template_info.get('name')
        enc_file_name = template_name + '.encrypt'
        enc_file_path = os.path.join(api_cmn.one_touch_expansion_path, enc_file_name)
        if not os.path.exists(enc_file_path):
            raise Exception(f'template {template_name} encrypted file not exist')
        enc = file_encrypt.EncryptLocalFile(enc_file_path, 'decrypt')
        template_reader = enc.decrypt_file_to_stream()
        if template_info.get('type') != 'lld':
            return template_name, template_reader
        lld_parser = scan_excel.LLDExcelParser(template_reader.read())
        tmp_template_name = os.path.splitext(template_name)[0] + '_paas.xlsx'
        return tmp_template_name, lld_parser.gen_paas_template()

    def _call_cosmos_check(self):
        template_name, template_reader = self._get_paas_template_reader()
        language = self.task.get_add_info().get('language', 'en')
        params = self.cosmos_query_param
        LOG.info(f"cosmos template check, template name: {template_name}, "
                 f"language: {language}, log stream params: {params}")
        meta = {"language": language}
        response = self.cosmos_client.start_scale_out_template_check(
            template_name, meta, template_reader, params)
        LOG.info(f"call cosmos template check response: {response}")
        return response

    def _query(self):
        result = self.cosmos_client.get_scale_out_template_check_result()
        LOG.info('cosmos template check origin result: %s', result)
        check_items = []
        for d in result.pop('details', []):
            msg = f"{d['message']}\n{d['detail']}" if d.get('detail') else d['message']
            check_items.append({
                'name': d['checkitem'],
                'status': d['level'],
                'message': msg,
            })
        status_count = result.pop('statistics', {})
        status_count['total'] = sum(status_count.values())
        result['check_results'] = {
            'status_count': status_count,
            'check_items': check_items,
        }
        return result
