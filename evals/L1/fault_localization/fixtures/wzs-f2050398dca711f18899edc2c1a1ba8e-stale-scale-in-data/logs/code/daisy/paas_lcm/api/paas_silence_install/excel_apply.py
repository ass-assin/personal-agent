# coding: utf-8
import ast
import traceback
from collections import defaultdict
import six
import copy

from typing import Any, List

from paas_lcm.common import utils
import daisy.db
from oslo_log import log as logging
from oslo_config import cfg
from webob.exc import HTTPBadRequest
import paas_lcm.api.common as api_cmn
from paas_lcm.api.backends import common as paas_bd_cmn
from paas_lcm.api.backends import network_common
from paas_lcm.api import networks

from paas_lcm.api.backends.openpalette import common as op_cmn
from paas_lcm.common.paas import is_new_fusionized_scenario
from paas_lcm.common.file import write_file
from paas_lcm.infra.client.tecsclient import KeystoneClient
from paas_lcm.api.backends.openpalette import paasclient
import daisy.registry.client.v1.api as registry

CONF = cfg.CONF
LOG: logging.BaseLoggerAdapter = logging.getLogger(__name__)

PAAS_NODE_TYPE = ["PaaSController", "Minion"]
DEFAULT_CONTROLLER_GROUP = "controllergroup-01"


def meta_to_headers(fields):
    headers = {}
    fields_copy = copy.deepcopy(fields)
    for key, value in six.iteritems(fields_copy):
        if value is None:
            value_str = value
        elif not isinstance(value, six.string_types):
            value_str = str(value)
        else:
            value_str = value
        headers['%s' % key] = value_str
    return headers


class PartitionApply(object):
    def __init__(self, req, meta):
        self.req = req
        self.paas_excel_data = meta['excel_data']
        self.host_list = meta['host_list']
        self.storage_templates = self.analyse_storage_templates()

    def analyse_storage_templates(self):
        storage_templates = {}
        for storage_template in self.paas_excel_data.get('storage_templates',
                                                         []):
            storage_template_name = storage_template.get('name')
            if (not storage_template_name or storage_template.get(
                    'disk_type', '') != 'Local'):
                continue
            partition_info = {}
            partition_size = storage_template.get('partition_size')
            if not isinstance(partition_size, list):
                partition_size = [partition_size]
            mountpoint = storage_template.get('mountpoint')
            if not isinstance(mountpoint, list):
                mountpoint = [mountpoint]
            try:
                for i in range(len(partition_size)):
                    mp = mountpoint[i]
                    ps = partition_size[i]
                    if mp not in api_cmn.PARTITION_SUPPORT_LV_NAME:
                        continue
                    partition_info[mp] = int(ps)
                storage_templates[storage_template_name] = partition_info
            except Exception as e:
                msg = "analyse %s failed:%s" % (storage_template_name, e)
                LOG.error(msg)
        return storage_templates

    def get_hosts_partition_info(self):
        hosts_partition_info = {}
        for node in self.paas_excel_data.get('nodes', []):
            if node.get('type', '') != 'BM' or not node.get('hostname'):
                continue
            if not node.get('storage_templates'):
                continue
            node_storage_templates = node.get('storage_templates').split(',')
            for node_storage_template in node_storage_templates:
                if node_storage_template in self.storage_templates.keys():
                    hosts_partition_info[node["hostname"]] = self.storage_templates[node_storage_template]  # noqa
        return hosts_partition_info

    def apply_partition_info(self, excel_hosts_id):
        hosts_partition_info = self.get_hosts_partition_info()
        for host in self.host_list:
            hostname = host.get('name')
            if hostname not in hosts_partition_info.keys() or \
                    (excel_hosts_id and host.get('id') not in excel_hosts_id):
                continue
            host_partition_info = hosts_partition_info.get(hostname, None)
            if not host_partition_info:
                continue
            registry.update_host_metadata(self.req.context, host['id'],
                                          {"partition_info": host_partition_info})


class SilenceExcel(object):
    def __init__(self, req, meta):
        self.req = req
        self.excel_data = meta.get('excel_data')
        self.is_recover = meta.get("recover_openpalette", False)
        self.db_api = daisy.db.get_api()
        self.cluster_id = meta['cluster_id']
        self.default_cluster_id = ''
        self.host_list = []
        self.target_excel_nodes = []
        self.tcf_scenario_id = ''
        self.net_obj = networks.Controller()
        self.paas_net_to_tecs_dict = {api_cmn.NET_API_TYPE: 'MANAGEMENT',
                                      api_cmn.NET_IAPI_TYPE: 'PUBLICAPI',
                                      api_cmn.NET_STO_TYPE: 'STORAGE_DATA'}
        self.active_hosts_name = []
        self.used_ips_from_table = {}

    def excel_apply(self):
        # update excel data to db
        global_config = self.db_api.global_config_get(self.req.context)
        self.tcf_scenario_id = global_config.get('tcf_scenario_id')
        self.update_global_config(global_config)

        self.host_list, self.target_excel_nodes = self.check_node_config()
        self.assign_node_type()
        self.add_hosts_to_clusters()
        self.update_hosts_trunk_info()
        self.set_bond_hosts_nics(self.req)
        self.set_networks_to_db(self.req)

        # 场景3跳过自动映射
        if self.tcf_scenario_id != '3' and self.excel_data.get('networks'):
            self.adapt_cluster_ssh_hosts()
        self.assigned_ips_for_nodes(self.req)
        self._convert_paas_excel_net_type()

    def adapt_cluster_ssh_hosts(self,):
        hosts_id = self.filter_not_active_hosts_id()
        adapt_net = network_common.NetworkCommon(self.req.context)
        adapt_net.adapt_cluster_ssh_hosts_netplanes(
            cluster_id=self.cluster_id, hosts_id=hosts_id)

    def _convert_paas_excel_net_type(self):
        # 自举json文件中，网络类型只能为net_api、net_iapi、net_sto，
        # 如果原始excel填了MANAGEMENT、PUBLICAPI、STORAGE_DATA，在这里修正。
        tecs_net_to_paas_dict = {v: k for k, v in
                                 self.paas_net_to_tecs_dict.items()}
        self.data_conversion(
            self.excel_data.get('networks', []), tecs_net_to_paas_dict)

    def update_global_config(self, global_config):
        excel_global_config = self.excel_data['global'][0]
        config_items = global_config['config_items']
        scale_id = excel_global_config.get('target_cim_scale', 'scale_0')
        is_new_6 = self.check_new_fusionized_tcf(scale_id)
        if is_new_6 is not None:
            config_items.update({'is_new_fusionized_tcf': is_new_6})

        auto_enhance = excel_global_config.get("auto_enhance")
        auto_enhance_template = excel_global_config.get(
            "auto_enhance_template")
        LOG.info("update auto_enhance %s and auto_enhance_template %s "
                 "to global_config" % (auto_enhance, auto_enhance_template))
        config_items.update({"auto_enhance": auto_enhance,
                             "auto_enhance_template": auto_enhance_template})

        if excel_global_config.get("infranw_mode") == 'overlay':
            is_external_slb = excel_global_config.get("is_external_slb")
            if not is_external_slb:
                if self.tcf_scenario_id != '2':
                    is_external_slb = 'true'
                else:
                    is_external_slb = 'false'
            LOG.info("add overlay info is_external_slb %s to config_items"
                     % is_external_slb)
            config_items.update({'infranw_mode': 'overlay',
                                 'is_external_slb': is_external_slb})
        self.db_api.global_config_update(self.req.context, global_config['id'],
                                         {'config_items': config_items})

    def filter_not_active_hosts_id(self):
        cluster_hosts = self.db_api.column_hosts_get(
            self.req.context, 'id,name,status_list',
            filters={"cluster_id": self.cluster_id})
        # if hosts_id is empty, all hosts will be return when adapt ssh,
        # so add a fake host
        hosts_id = ["fake"]
        for host in cluster_hosts:
            openpalette_status = host.get('status_list', {}).get(
                'openpalette', {}).get('status')
            if openpalette_status in ['complete', 'active']:
                continue
            hosts_id.append(host['id'])
        return hosts_id

    def _get_hosts_assigned_networks_dict(self, req):
        all_nodes = self.excel_data.get('nodes', [])
        host_id_networks_dict = defaultdict(list)
        node_templates = self.excel_data.get('node_templates', [])
        templates_name_dict = utils.convert_list_data_to_dict_by_keys(
            ['name'], node_templates)['name']
        for excel_node in all_nodes:
            host_id = self.db_api.get_host_id_by_name(
                req.context, excel_node['hostname']) if \
                excel_node.get('hostname') else ''
            if not host_id:
                host_name = excel_node['hostname'] if \
                    excel_node.get('hostname') else excel_node['name']
                msg = 'Host with hostname {} not exist in ' \
                      'db'.format(host_name)
                LOG.info(msg)
                continue
            node_template_name = excel_node.get('node_templates', '')
            host_node_tempalte = templates_name_dict.get(
                node_template_name, {})
            if not host_node_tempalte:
                msg = 'Host with hostname {} does not config ' \
                      'node_templates'.format(excel_node['hostname'])
                LOG.info(msg)
                continue
            mapping_networks = host_node_tempalte['mapping_networks']
            if isinstance(mapping_networks, list):
                for assiged_networks in mapping_networks:
                    host_id_networks_dict[host_id].extend(
                        assiged_networks.split(','))
            else:
                host_id_networks_dict[host_id].extend(
                    mapping_networks.split(','))
        return dict(host_id_networks_dict)

    def check_fusion_nodes_ip(self, req, paas_networks):
        excel_hosts_id = [host['id'] for host in self.host_list
                          if host.get('id')]
        if not excel_hosts_id:
            LOG.info('No host need to check fusion nodes ip')
            return
        hosts_assigned_networks = self._get_hosts_assigned_networks_dict(req)
        for network in paas_networks:
            # net_mgmt 目前场景3才有的平面，给ceph使用
            if (network['network_type'] == 'MANAGEMENT'
                    and network['name'] != 'net_mgmt'):
                paas_bd_cmn.check_fusion_nodes_ip(
                    req, excel_hosts_id, network, 'MANAGEMENT',
                    hosts_assigned_networks=hosts_assigned_networks)

    def check_new_fusionized_tcf(self, scale_id):
        tmp = scale_id.split("_")
        if len(tmp) <= 1:
            scale_id = 1
        else:
            scale_id = tmp[1]
        if not scale_id:
            msg = 'scale_id: %s in GlobalConfig is invalid' % scale_id
            LOG.error(msg)
            raise Exception(msg)

        if self.tcf_scenario_id != '6':
            return

        config_file = '/etc/daisy/daisy-api.conf'
        try:
            if int(scale_id) <= 1:
                CONF.is_new_fusionized_tcf = False

            # write to config file
            write_file(config_file, "is_new_fusionized_tcf",
                       CONF.is_new_fusionized_tcf)
            LOG.info('write key is_new_fusionized_tcf=%s to file %s succ' % (
                CONF.is_new_fusionized_tcf, config_file))
            return CONF.is_new_fusionized_tcf
        except Exception as e:
            LOG.exception('check scale_id or write file error: %s' % str(e))
            raise Exception(e)

    def _validate_node_type(self, node_type):
        for item in node_type:
            if item not in PAAS_NODE_TYPE:
                raise Exception('invalid node type %s' % item)

    def _get_host_info(self, cur_hosts_dict, node, node_type):
        hostname = node.get('hostname') or node.get('name')
        host_info = cur_hosts_dict[hostname]
        openpalette_status = host_info.get('status_list', {}).get(
            'openpalette', {}).get('status')
        if openpalette_status in ['complete', 'active']:
            self.active_hosts_name.append(hostname)
        ori_node_type = \
            set(host_info['node_type']) - set(PAAS_NODE_TYPE)
        update_node_type = set(ori_node_type) | set(node_type)
        host_info['node_type'] = list(update_node_type)
        LOG.info(f"hostname {hostname} node_type: {host_info['node_type']}")
        paas_bd_cmn.check_node_type_fusible(host_info['node_type'])
        if 'PaaSController' not in host_info['node_type']:
            return host_info

        controller_group = node.get('controllergroup')
        controller_group = controller_group or DEFAULT_CONTROLLER_GROUP
        host_info['controllergroup'] = controller_group
        LOG.info(f"host '{hostname}' controllergroup={controller_group}")
        if controller_group != DEFAULT_CONTROLLER_GROUP:
            return host_info

        if self.active_hosts_name:
            LOG.info("there are %s active hosts, scale out scenario not need "
                     "to assign caisson_node to default controller group "
                     "hosts", len(self.active_hosts_name))
            return host_info
        if 'caisson_node' not in host_info['node_type']:
            LOG.info(f"add caisson_node to {host_info['name']}")
            host_info['node_type'].append('caisson_node')  # noqa
        return host_info

    def _get_node_type(self, node):
        node_type_str = node.get('node_type') or node.get('role')
        node_type = node_type_str.split('/')
        return node_type

    def check_node_config(self) -> tuple[List, List]:
        excel_nodes = self.excel_data.get('nodes', [])
        required_fields = ['name', 'role', 'type', 'node_type']
        cur_hosts = self.db_api.column_hosts_get(
            self.req.context, 'id,name,node_type,discover_mode,status_list')
        LOG.info(f"cur hosts: {len(cur_hosts)}, "
                 f"names: {[host['name'] for host in cur_hosts]}")
        cur_hosts_dict = {host['name']: host for host in cur_hosts}
        target_hosts = []
        target_excel_nodes = []
        for node in excel_nodes:
            self.validate_node(node, required_fields)
            node_type = self._get_node_type(node)
            self._validate_node_type(node_type)
            hostname = node.get('hostname') or node.get('name')
            LOG.info(f"check host '{hostname}': excel_node_type={node_type}")
            if hostname and cur_hosts_dict.get(hostname):
                host_info = self._get_host_info(
                    cur_hosts_dict, node, node_type)
                target_hosts.append(host_info)
                node['host_id'] = host_info['id']
                target_excel_nodes.append(node)
        return target_hosts, target_excel_nodes

    def validate_node(self, node, required_fields):
        for field, value in node.items():
            if field in required_fields and not value:
                raise Exception('no %s in node' % field)

    def assign_node_type(self):
        LOG.info("Begin to assign node type.")
        try:
            update_hosts = dict()
            for host in self.host_list:
                update_hosts[host['id']] = {'node_type': host['node_type']}
            self.db_api.udpate_hosts_columns(self.req.context, update_hosts)
        except Exception as e:
            msg = "Failed to assign node_type. %s" % e
            LOG.error(msg)
            raise Exception(msg)

    def get_cassion_info(self, default_clusters):
        caisson_cluster_id = ''
        caisson_group_meta = {}
        for cluster_meta in default_clusters:
            if cluster_meta['name'].lower() == "caisson":
                caisson_cluster_id = cluster_meta['id']
                break
        groups_meta = self.db_api.group_get_all(
            self.req.context,
            filters={"cluster_id": caisson_cluster_id})
        for group_meta in groups_meta:
            if group_meta["type"] == "default":
                caisson_group_meta = group_meta
                break
        return caisson_cluster_id, caisson_group_meta

    def add_hosts_to_caisson_group(self, caisson_group_meta, group_host_ids):
        if not group_host_ids:
            return

        caisson_group_id = caisson_group_meta["id"]
        self.db_api.group_hosts_add(self.req.context, caisson_group_id,
                                    group_host_ids)

    def add_hosts_to_clusters(self):
        cluster_host_ids = []
        default_cluster_host_ids = []
        default_clusters = []
        if self.tcf_scenario_id in ['2', '3'] \
                or is_new_fusionized_scenario(self.req.context, self.tcf_scenario_id):
            default_clusters = self.db_api.cluster_get_all(
                self.req.context, filters={"type": "Default"})
            if default_clusters:
                self.default_cluster_id = default_clusters[0]['id']
        for host in self.host_list:
            cluster_host_ids.append(host['id'])
            if self.default_cluster_id \
                    and 'PaaSController' in host['node_type'] \
                    and 'caisson_node' in host['node_type']:
                default_cluster_host_ids.append(host['id'])
        if cluster_host_ids:
            LOG.info('add hosts %s to cluster %s' % (
                cluster_host_ids, self.cluster_id))
            self.db_api.add_hosts_to_cluster(
                self.req.context, self.cluster_id, cluster_host_ids)
        if self.default_cluster_id and default_cluster_host_ids:
            LOG.info('add hosts %s to cluster %s' % (
                default_cluster_host_ids, self.default_cluster_id))
            self.db_api.add_hosts_to_cluster(
                self.req.context, self.default_cluster_id,
                default_cluster_host_ids)
            if is_new_fusionized_scenario(self.req.context,
                                          self.tcf_scenario_id):
                _, caisson_group_meta = self.get_cassion_info(default_clusters)
                LOG.info('add hosts %s to group %s in new 6 scenario' % (
                    default_cluster_host_ids, caisson_group_meta['id']))
                self.add_hosts_to_caisson_group(caisson_group_meta,
                                                default_cluster_host_ids)

    def unset_host_version(self):
        # ensure install backends step not install common service version
        for host in self.host_list:
            filters = {'host_id': host['id'], 'target_name': 'common_service'}
            self.db_api.delete_host_version_member(self.req.context, filters)
            LOG.info('delete host %s common_server version completely'
                     % host['id'])

    def update_hosts_trunk_info(self):
        if self.tcf_scenario_id in ('6', '2') and self.excel_data.get(
                'node_templates') and self.target_excel_nodes:
            LOG.info('update hosts trunk info to db')
            op_cmn.update_trunk_info(
                self.req, self.target_excel_nodes,
                self.excel_data['node_templates'])
        else:
            LOG.info('no need to update hosts trunk info')

    def data_conversion(self, networks, type_conversion_dict):
        # 网络表转换
        for net in networks:
            if net['name'] == 'net_mgmt' and self.tcf_scenario_id == '3':
                # 目前只有场景3有名为net_mgmt的平面，给ceph使用
                continue
            if net['type'] in type_conversion_dict:
                net['type'] = type_conversion_dict[net['type']]

    def format_networks_by_subnet_type(self, all_networks):
        format_networks = []
        for network in all_networks:
            if network['type'] not in api_cmn.PAAS_SUPPORT_NET_TYPE:
                continue
            sub_net_names = network['subnet_names']
            if isinstance(sub_net_names, list):
                for index in range(len(sub_net_names)):
                    network_detail = {}
                    for key in network:
                        if isinstance(network[key], list):
                            network_detail[key] = network[key][index]
                        else:
                            network_detail[key] = network[key]
                    format_networks.append(network_detail)
            else:
                format_networks.append(copy.deepcopy(network))
        return format_networks

    def is_dual_stack_network(self, format_networks, network_type):
        ip_versions = set()
        for network in format_networks:
            if network['type'] != network_type:
                continue
            cidrs = network['cidrs']
            if not cidrs:
                continue
            ipversion = utils.get_ip_version(cidrs)
            ip_versions.add(ipversion)
        return len(ip_versions) == 2

    def _get_default_ip_version(self, net_type, global_config):
        ipstack_keys = {
            api_cmn.NET_IAPI_TYPE: 'net_iapi_ipstack_default',
            api_cmn.NET_OM_TYPE: 'net_om_ipstack_default',
            api_cmn.NET_API_TYPE: 'netapi_default_ip_version'}
        ipstack_val = global_config.get(ipstack_keys[net_type])
        if not ipstack_val and net_type == api_cmn.NET_OM_TYPE:
            ipstack_val = global_config.get(
                ipstack_keys[api_cmn.NET_IAPI_TYPE])
        default_ip_ver = 'IPv6' if ipstack_val == 'v6' else 'IPv4'
        if net_type == api_cmn.NET_API_TYPE:
            bind_ip_ver = utils.get_bind_host_version()
            if default_ip_ver != bind_ip_ver:
                LOG.warning('%s default stack is %s in global config, '
                            'but daisy bind ip version is %s, '
                            'use bind ip version as default stack',
                            net_type, ipstack_val, bind_ip_ver)
                default_ip_ver = bind_ip_ver
        return default_ip_ver

    def get_dual_stack_default_ip_ver(self, format_networks, global_config):
        dual_stack_default_ip_ver = {}
        net_types = [api_cmn.NET_IAPI_TYPE,
                     api_cmn.NET_OM_TYPE, api_cmn.NET_API_TYPE]
        for net_type in net_types:
            format_type = self.paas_net_to_tecs_dict.get(net_type, net_type)
            if self.is_dual_stack_network(format_networks, format_type):
                default_ip_ver = self._get_default_ip_version(
                    net_type, global_config)
                dual_stack_default_ip_ver[format_type] = default_ip_ver
        return dual_stack_default_ip_ver

    def exec_format_networks(self, format_networks, dual_stack_default_ip_ver):
        # 暂时需要入库的字段
        need_keys = ['ip_ranges', 'name', 'network_type',
                     'physnet_name', 'segmentation_id',
                     'segmentation_type', 'is_default_gw',
                     'vips', 'vlan_id', 'is_default_stack']
        all_network_type_dict = api_cmn.get_all_network_type_dict()
        for network in format_networks:
            for key in list(network.keys()):
                if network[key] in api_cmn.EMPTY_DATA:
                    network[key] = ''
                if key[-1] == 's' and key not in \
                        ['vips', 'ip_ranges', 'allocation_pools']:
                    true_key = key[:-1]
                else:
                    true_key = key
                network[true_key] = network[key]
            # paas模板兼容，历史上physnet和physical_network两个名字交替使用过
            network['physnet_name'] = (network.get('physnet')
                                       or network.get('physical_network')
                                       or '')
            network['segmentation_id'] = network['segment_id']
            net_type = network['type']
            support_multi_cidr = all_network_type_dict.get(
                net_type, {}).get('multi_cidr_planes', False)
            network['vlan_id'] = (str(network['segmentation_id']) if
                                  not support_multi_cidr else '')
            network['segmentation_type'] = network['network_isolation_type']
            network['network_type'] = net_type
            network['cluster_id'] = self.cluster_id
            network['is_default_gw'] = 1 if \
                network['is_default_gateway'] == 'yes' else 0
            network['ip_ranges'] = self.get_ip_ranges(
                network, support_multi_cidr)
            network['is_default_stack'] = 1
            net_ip_ver = api_cmn.get_network_ip_version(network)
            if net_type in dual_stack_default_ip_ver.keys() and \
                    net_ip_ver != dual_stack_default_ip_ver[net_type]:
                network['is_default_stack'] = 0
            LOG.info("network_type: %s, ip version: %s, is_default_stack: %s",
                     net_type, net_ip_ver, network['is_default_stack'])
            for key in list(network.keys()):
                if key not in need_keys:
                    del network[key]
        LOG.info("format_networks:%s" % format_networks)
        return format_networks

    def filter_empty_network_line(self, networks):
        return [n for n in networks if n.get('cidrs', '')]

    def get_format_networks_info(self, excel_data):
        # net_api、net_iapi、net_sto需要转换的网络类型再入库，net_om不转换。
        all_networks = copy.deepcopy(excel_data['networks'])
        self.data_conversion(all_networks, self.paas_net_to_tecs_dict)
        format_networks = self.format_networks_by_subnet_type(all_networks)
        format_networks = self.filter_empty_network_line(format_networks)
        dual_stack_default_ip_ver = self.get_dual_stack_default_ip_ver(
            format_networks, excel_data.get("global")[0])
        return self.exec_format_networks(format_networks,
                                         dual_stack_default_ip_ver)

    def get_ip_ranges(self, network_dict, support_multi_cidr):
        ip_ranges = []
        net_ip_range = network_dict['allocation_pools']
        netmask = ''
        if network_dict['cidr']:
            network_dict['cidr'] = \
                utils.cidr_convert_to_right_format(network_dict['cidr'])
            netmask = utils.cidr_to_netmask(network_dict['cidr'])
        if network_dict['gateway']:
            network_dict['gateway'] = \
                utils.validate_ip_addr(network_dict['gateway'], netmask)
        vlan_id = (str(network_dict['segmentation_id']) if
                   support_multi_cidr else '')
        if net_ip_range:
            ranges = net_ip_range.replace(
                "\n", "").replace(" ", "").split(",")
            for temp_range in ranges:
                ip_range = {
                    'gateway': network_dict['gateway'],
                    'cidr': network_dict['cidr'],
                    'vlan_id': vlan_id,
                    'start': utils.get_format_ip(temp_range.split('-')[0]),
                    'end': utils.get_format_ip(temp_range.split('-')[1])
                }
                ip_range['start'] = \
                    utils.validate_ip_addr(ip_range['start'], netmask)
                ip_range['end'] = \
                    utils.validate_ip_addr(ip_range['end'], netmask)
                ip_ranges.append(ip_range)
        else:
            ip_range = {
                'gateway': network_dict['gateway'],
                'cidr': network_dict['cidr'],
                'start': '',
                'end': '',
                'vlan_id': vlan_id,
            }
            ip_ranges.append(ip_range)
        return ip_ranges

    def set_networks_to_db(self, req: Any) -> None:
        try:
            format_networks = self.get_format_networks_info(self.excel_data)
            api_cmn.valid_cluster_networks(format_networks)
            # net_mgmt is a special netplane for ume dataplane
            mgnt_networks = [network for network in format_networks
                             if network['network_type'] == 'MANAGEMENT']
            paas_bd_cmn.check_cluster_network_version(
                req, self.cluster_id, mgnt_networks, "MANAGEMENT")
            self.check_fusion_nodes_ip(req, mgnt_networks)
            self.net_obj.add_paas_networks_to_db(
                req, self.cluster_id, format_networks, self.default_cluster_id,
                self.tcf_scenario_id)
            if self.should_assigend_daisy_vip(req):
                self.assign_daisy_vip_form_net_api_vips(req, mgnt_networks)
            self.add_vips_to_db(req, format_networks)
            LOG.info("befor of add_msb_router_om_net_iapi_ip_to_db")
            self.add_msb_router_om_net_iapi_ip_to_db(req, format_networks)
        except Exception as e:
            msg = 'set network to db failed, %s' \
                  % utils.exception_to_str(e)
            LOG.error(traceback.format_exc())
            LOG.error(msg)
            raise HTTPBadRequest(msg)

    @staticmethod
    def _parse_vips_to_ip_list(vips_str: str) -> List[str]:
        vip_range_str = vips_str.split(',')
        vips_list = []
        for vips in vip_range_str:
            vips = vips.replace(' ', '')
            if not vips:
                continue
            parts = vips.split('-')
            vips_list.extend(utils.list_ips_in_ip_ranges(parts[0], parts[-1]))
        LOG.info('len vips list %s' % len(vips_list))
        return vips_list

    def assign_daisy_vip_form_net_api_vips(self, req, mgnt_networks) -> None:
        local_mgnt_ip = paas_bd_cmn.get_local_mgnt_ip()
        node_ip_version = utils.get_ip_version(local_mgnt_ip)
        for network in mgnt_networks:
            # for multiple net_api planes
            if network['name'] != "net_api":
                continue
            if network['ip_version'] != node_ip_version:
                continue
            vips_list = self._parse_vips_to_ip_list(network.get('vips', ''))
            if not vips_list:
                LOG.info('not fount vips in net %s' % network['name'])
                continue
            daisy_vip = vips_list[0]
            cluster_id = self.__get_default_cluster_id(req)
            network_common.NetworkCommon(
                req.context).update_daisy_mgnt_vip(req, daisy_vip, cluster_id)
            return

        msg = "no get daisy vip in api networks: %s" % mgnt_networks
        LOG.error(msg)
        raise Exception(msg)

    def should_assigend_daisy_vip(self, req) -> bool:
        if self.tcf_scenario_id not in ['2', '3']:
            return False

        if self.is_recover:
            return False

        controller_hosts = 0
        for host in self.host_list:
            if "PaaSController" in host['node_type']:
                controller_hosts += 1
        if controller_hosts == 1:
            return False

        cluster_id = self.__get_default_cluster_id(req)
        vips_dict = network_common.NetworkCommon(
            req.context).get_daisy_mgnt_vip(req, cluster_id)
        if vips_dict:
            LOG.info("daisy mgnt vip exist: %s" % vips_dict)
            return False
        return True

    def __get_default_cluster_id(self, req: Any) -> str:
        clusters = self.db_api.cluster_get_all(
            req.context, filters={"type": "Default"})
        if not clusters:
            raise Exception('not found default cluster')
        return clusters[0]['id']

    @staticmethod
    def is_original_network_with_used_vips(original_ip_ranges):
        for ip_range in original_ip_ranges:
            used_ips = ast.literal_eval(ip_range['used_ips'] or '[]')
            for used_ip in used_ips:
                if 'vip' in list(used_ip.values()):
                    return True
        LOG.warning(
            'original network does not have vips, ip ranges scale will skip')
        return False

    def filter_mgnt_subnet(self, subnet_dict):
        mgnt_subnet_dict = copy.deepcopy(subnet_dict)
        for subnet_name, net in subnet_dict.items():
            if net['network_type'] != "MANAGEMENT":
                del mgnt_subnet_dict[subnet_name]
        return mgnt_subnet_dict

    def get_keystone_client(self, keystone_config):
        keystone_vip = keystone_config.get('keystone_vip')
        use_ssl = keystone_config.get('use_ssl')
        keystone_client = KeystoneClient(keystone_vip, use_ssl=use_ssl,
                                         insecure=True)
        return keystone_client

    def add_vips_to_db(self, req, format_networks):
        paas_networks = self.get_db_paas_networks(req)
        network_name_dict = utils.convert_list_data_to_dict_by_keys(
            ['subnet_name'], paas_networks)['subnet_name']
        for network in format_networks:
            cidr = network['ip_ranges'][0]['cidr']
            if not cidr:
                continue
            ip_version = utils.get_ip_version(cidr)
            subnet_name = network['name'] + '_' + ip_version[2:]
            db_network = network_name_dict.get(subnet_name)
            if not db_network:
                continue
            vips = network['vips'].split(',')
            vips_list = []
            for vip in vips:
                vip = vip.replace(' ', '')
                if not vip:
                    continue
                vip_start = vip.split('-')[0]
                vip_end = vip.split('-')[-1]
                if utils.ip_into_int(vip_start) > \
                        utils.ip_into_int(vip_end):
                    msg = 'Error, vip start should be less than vip end'
                    LOG.error(msg)
                    raise HTTPBadRequest(msg)
                tmp_vips_list = utils.list_ips_in_ip_ranges(
                    vip_start, vip_end)
                vips_list.extend(tmp_vips_list)
            ip_ranges = db_network['ip_ranges']
            used_ips = ast.literal_eval(ip_ranges[0]['used_ips'] or '[]')
            for vip in vips_list:
                if {vip: 'vip'} not in used_ips:
                    used_ips.append({vip: 'vip'})
            LOG.info('update network %s used ips: %s' %
                     (db_network['name'], str(used_ips)))
            self.db_api.update_used_ips_to_ip_ranges(
                req.context, str(used_ips), db_network['id'])

    def add_msb_router_om_net_iapi_ip_to_db(self, req, format_networks):
        ipv4_ip, ipv6_ip = self.get_msb_router_om_net_iapi_ip()
        if not ipv4_ip and not ipv6_ip:
            LOG.warning('no config msb_router_om_net_iapi_ip, no need add')
            return

        target_network = self.get_net_iapi_network(format_networks)
        if not target_network:
            LOG.warning('there has no network net_iapi')
            return

        LOG.info('add msb_router_om_net_iapi_ip to db used_ip')
        db_networks_dict = self.get_db_paas_network_dict(req)
        for ip_range in target_network['ip_ranges']:
            cidr = ip_range['cidr']
            ip_version = utils.get_ip_version(cidr)
            subnet_name = target_network['name'] + '_' + ip_version[2:]
            db_network = db_networks_dict.get(subnet_name)
            if not db_network:
                LOG.warning(
                    'there has no subnet_name %s in db_networks', subnet_name)
                continue
            if ip_version == 'IPv4':
                self.update_msb_ips_to_db(req, db_network, ipv4_ip)
            if ip_version == 'IPv6':
                self.update_msb_ips_to_db(req, db_network, ipv6_ip)

    def get_msb_router_om_net_iapi_ip(self):
        """ only new scenario 6 has msb_router_om_net_iapi_ip
        """
        ipv4_ip = ''
        ipv6_ip = ''
        global_config = self.excel_data.get('global', [])
        if not global_config:
            return ipv4_ip, ipv6_ip
        msb_router_om_vip = global_config[0].get('msb_router_om_net_iapi_ip')
        LOG.info('msb_router_om_net_iapi_ip config in global execl is %s',
                 msb_router_om_vip)
        config_ips = []
        if msb_router_om_vip:
            config_ips = msb_router_om_vip.split(',')

        if not config_ips:
            return ipv4_ip, ipv6_ip

        for ip in config_ips:
            ip_version = utils.get_ip_version(ip)
            if ip_version == "IPv6":
                ipv6_ip = ip
            elif ip_version == "IPv4":
                ipv4_ip = ip
        LOG.info('get msb_router_om_net_iapi_ip ipv4_ip: %s, ipv6_ip: %s',
                 ipv4_ip, ipv6_ip)
        return ipv4_ip, ipv6_ip

    @staticmethod
    def get_net_iapi_network(format_networks):
        net_iapi_network = None
        for network in format_networks:
            if network['name'] == 'net_iapi':
                net_iapi_network = network
                break
        return net_iapi_network

    def get_db_paas_network_dict(self, req):
        paas_networks = self.get_db_paas_networks(req)
        network_name_dict = utils.convert_list_data_to_dict_by_keys(
            ['subnet_name'], paas_networks)['subnet_name']
        return network_name_dict

    def update_msb_ips_to_db(self, req, db_network, msb_ip):
        is_add_new_ip = False
        ip_ranges = db_network['ip_ranges']
        used_ips = ast.literal_eval(ip_ranges[0]['used_ips'] or '[]')
        db_ips = [list(used_ip.keys())[0] for used_ip in used_ips]
        db_ip_types = [list(used_ip.values())[0] for used_ip in used_ips]
        if msb_ip not in db_ips:
            used_ips.append({msb_ip: 'msb_router_om_net_iapi_ip'})
            is_add_new_ip = True
        else:
            ip_type = db_ip_types[db_ips.index(msb_ip)]
            if ip_type != 'msb_router_om_net_iapi_ip':
                err_msg = \
                    'msb_router_om_net_iapi_ip %s is exists in used_ips %s' \
                    % (msb_ip, used_ips)
                LOG.error(err_msg)
                raise Exception(err_msg)
            else:
                LOG.info('msb_router_om_net_iapi_ip %s is already in db,'
                         'no need add again' % msb_ip)

        if is_add_new_ip:
            LOG.info('update network %s used ips: %s' % (db_network['name'],
                                                         str(used_ips)))
            self.db_api.update_used_ips_to_ip_ranges(
                req.context, str(used_ips), db_network['id'])

    def get_default_gateway(self, req):
        column = ['ip_ranges', 'ip_version', 'is_default_gw']
        default_gateway = {}
        origin_paas_nets = self.db_api.column_networks_get(
            req.context, column, filters={'cluster_id': self.cluster_id})
        for paas_net in origin_paas_nets:
            cidr = paas_net['ip_ranges'][0]['cidr']
            ip_version = utils.get_ip_version(cidr)
            gateway = paas_net['ip_ranges'][0]['gateway']
            is_default_gw = paas_net['ip_ranges'][0]['is_default_gw']
            if gateway and is_default_gw:
                default_gateway[ip_version] = gateway
        return default_gateway

    def get_db_paas_networks(self, req):
        column = ['ip_ranges', 'network_type', 'ip_version',
                  'vlan_id', 'segmentation_type']
        origin_paas_nets = self.db_api.column_networks_get(
            req.context, column, filters={'cluster_id': self.cluster_id})
        for paas_net in origin_paas_nets:
            cidr = paas_net['ip_ranges'][0]['cidr']
            ip_version = utils.get_ip_version(cidr)
            paas_net['subnet_name'] = paas_net['name'] + '_' + ip_version[2:]
        return origin_paas_nets

    def assigned_ips_for_nodes(self, req, need_assigned_hosts=None,
                               need_assigned_net_type=None):
        all_nodes = self.excel_data.get('nodes', [])
        node_templates = self.excel_data.get('node_templates', [])
        if not node_templates:
            LOG.info('no node templates, no need to assigned ips')
            return
        templates_name_dict = utils.convert_list_data_to_dict_by_keys(
            ['name'], node_templates)['name']
        origin_paas_nets = self.get_db_paas_networks(req)
        paas_network_name_dict = utils.convert_list_data_to_dict_by_keys(
            ['subnet_name'], origin_paas_nets)['subnet_name']
        # for paas same cidr nets.
        # paas net ip not save in assigned_networks
        # so when paas nets have same cidr
        # we need know which net has assigned ips to host
        all_same_cidr_nets = self.get_same_cidr_paas_nets(origin_paas_nets)
        same_cidr_nets_assigned_ips = {}
        for same_cidr_nets in all_same_cidr_nets:
            same_cidr_net = ','.join(same_cidr_nets)
            same_cidr_nets_assigned_ips[same_cidr_net] = []
        host_same_cidr_nets_assigned_ips = {}
        all_node_names = set()
        for host_node in all_nodes:
            if host_node['name'] in all_node_names:
                msg = 'more than one %s in nodes' % host_node['name']
                LOG.error(msg)
                raise HTTPBadRequest(msg)
            all_node_names.add(host_node['name'])
            host_same_cidr_nets_assigned_ips[host_node['name']] = \
                copy.deepcopy(same_cidr_nets_assigned_ips)
        # need assiged ips network is net api,net iapi, net sto
        # set user assigned ips to db first
        try:
            # need to filter out unconfigured hosts from the paas template
            # for one-click scale-out
            need_config_nodes = [node for node in all_nodes
                                 if node.get('hostname')
                                 not in self.active_hosts_name]
            self.add_user_assigned_ips_to_db(
                req, need_config_nodes, templates_name_dict,
                paas_network_name_dict, host_same_cidr_nets_assigned_ips)
            for host_node in need_config_nodes:
                if 'PaaSController' in host_node['node_type'] and \
                        not self.active_hosts_name:
                    LOG.info(
                        f"no active hosts, install scenario, "
                        f"skip assign ips for controller host {host_node['name']}")
                    continue
                node_template = \
                    templates_name_dict[host_node['node_templates']]
                host_num = host_node['number']
                # only store same cidr nets assigned ips for current host
                same_cidr_nets_assigned_ips = \
                    host_same_cidr_nets_assigned_ips[host_node['name']]
                for key in host_node:
                    if not self.check_is_need_to_assign_ips(
                            key, need_assigned_hosts, need_assigned_net_type,
                            paas_network_name_dict, node_template, host_node):
                        continue
                    host_id = self._get_discovered_host_id(
                        host_node['hostname'])
                    subnet_name = self.get_subnet_name_by_node_ip_key(
                        host_node.get('name'), key, node_template,
                        paas_network_name_dict)
                    is_need_assigned_ips, same_cidr_nets = \
                        self.check_if_need_auto_assigned_ips(
                            subnet_name, same_cidr_nets_assigned_ips,
                            int(host_num))
                    user_assigned_ips = \
                        same_cidr_nets_assigned_ips[same_cidr_nets]
                    if not is_need_assigned_ips:
                        already_assigned_ips = \
                            same_cidr_nets_assigned_ips[same_cidr_nets]
                        msg = '%s has same cidr with %s, and same cidr nets' \
                              'have been assiged_ips %s' \
                              % (subnet_name, same_cidr_nets,
                                 already_assigned_ips)
                        LOG.info(msg)
                        LOG.info('for %s ,orig %s:%s, new %s:%s' %
                                 (host_node['hostname'], key,
                                  user_assigned_ips, key,
                                  already_assigned_ips))
                        host_node[key] = ','.join(already_assigned_ips)
                        continue
                    need_ip_nums = int(host_num) - len(user_assigned_ips)
                    if need_ip_nums < 1:
                        continue
                    paas_net = paas_network_name_dict[subnet_name]
                    auto_assigned_ips = \
                        self.net_obj.assign_ips_for_paas_network(
                            req, self.cluster_id, paas_net['name'],
                            paas_net['id'], need_ip_nums, host_id=host_id)
                    LOG.info('auto assigned ips for net %s, host %s: %s' %
                             (subnet_name, host_node['hostname'],
                              auto_assigned_ips))
                    # update ips to excel_data
                    assiged_ips = user_assigned_ips + auto_assigned_ips
                    LOG.info('for %s, orig %s:%s, new %s:%s' %
                             (host_node['hostname'], key,
                              user_assigned_ips, key, assiged_ips))
                    host_node[key] = ','.join(assiged_ips)
                    same_cidr_nets_assigned_ips[same_cidr_nets] = assiged_ips
                    # add assigned ips into assigned_networks or ip_ranges
                    self.add_auto_assigned_ips_to_db(
                        req, host_node, paas_network_name_dict[subnet_name],
                        auto_assigned_ips, node_template)
        except Exception as e:
            msg = 'auto assigned ips for nets failed, %s' \
                  % utils.exception_to_str(e)
            LOG.error(msg)
            raise HTTPBadRequest(msg)

    def add_auto_assigned_ips_to_db(self, req, host_node, net_detail,
                                    assigned_ips, node_template):
        host_id = self._get_discovered_host_id(host_node['hostname'])
        network_nic_mapping = \
            self.get_network_assigned_interface(node_template)
        assigned_interface_name = network_nic_mapping[
            net_detail['name']]
        assigned_networks = []
        if host_id:
            host_interfaces = self.db_api.host_interfaces_get_all(
                req.context, filters={'host_id': host_id})
            host_interfaces_name_detail_dict = \
                utils.convert_list_data_to_dict_by_keys(
                    ['name'], host_interfaces)['name']
            if assigned_interface_name not in host_interfaces_name_detail_dict:
                msg = "Interface '%s' not exist for host %s" % (
                    assigned_interface_name, host_node['hostname'])
                LOG.error(msg)
                raise HTTPBadRequest(msg)
            interface = host_interfaces_name_detail_dict[
                assigned_interface_name]
            for ip in assigned_ips:
                assigned_networks.append({
                    'ip': ip,
                    'interface_id': interface['id'],
                    'network_id': net_detail['id']
                })
        else:
            used_ips = net_detail['ip_ranges'][0]['used_ips'] or '[]'
            used_ips = ast.literal_eval(used_ips)
            for ip in assigned_ips:
                used_ips.append({ip: host_id})
            for ip_range in net_detail['ip_ranges']:
                ip_range['used_ips'] = str(used_ips)
            LOG.info('update network  %s used ips: %s' %
                     (net_detail['name'], used_ips))
            self.db_api.update_used_ips_to_ip_ranges(
                req.context, str(used_ips), net_detail['id'])
        self.db_api.add_assigned_networks(req.context, assigned_networks)

    def get_same_cidr_paas_nets(self, paas_networks):
        skip_networks_name = set()
        all_same_cidr_nets = []
        for network in paas_networks:
            if network['subnet_name'] in skip_networks_name:
                continue
            same_cidr_net_names = []
            same_cidr_nets = \
                api_cmn.get_same_cidr_networks(network, paas_networks)
            for net in same_cidr_nets:
                skip_networks_name.add(net['subnet_name'])
                same_cidr_net_names.append(net['subnet_name'])
            same_cidr_net_names.append(network['subnet_name'])
            all_same_cidr_nets.append(same_cidr_net_names)
        return all_same_cidr_nets

    def check_if_need_auto_assigned_ips(
            self, net_name, same_cidr_nets_assigned_ips,
            ip_nums):
        is_need_auto_assigned_ips = True
        for same_cidr_nets in same_cidr_nets_assigned_ips:
            if net_name in same_cidr_nets:
                is_need_auto_assigned_ips = ip_nums > len(
                    same_cidr_nets_assigned_ips[same_cidr_nets])
                return is_need_auto_assigned_ips, same_cidr_nets
        return is_need_auto_assigned_ips, None

    def check_is_need_to_assign_ips(self, key, need_assigned_hosts,
                                    need_assigned_net_type,
                                    paas_network_name_dict,
                                    node_template, host_node):
        if need_assigned_hosts and host_node['hostname'] \
                not in need_assigned_hosts:
            return False
        if 'ip' not in key or 'sto_mgt' in key:
            return False
        subnet_name = self.get_subnet_name_by_node_ip_key(
            host_node.get('name'), key, node_template,
            paas_network_name_dict)
        if subnet_name not in paas_network_name_dict:
            return False
        network_detail = paas_network_name_dict[subnet_name]
        if need_assigned_net_type and network_detail['network_type'] not in \
                need_assigned_net_type:
            return False
        if not self.check_is_net_assigned(
                node_template, network_detail['name']):
            return False
        return True

    def get_network_assigned_interface(self, node_template):
        network_nic_mapping = {}
        mapping_networks = node_template['mapping_networks']
        if isinstance(mapping_networks, list):
            for index, assiged_networks in enumerate(mapping_networks):
                nic = node_template['nics'][index]
                for assiged_network in assiged_networks.split(','):
                    network_nic_mapping[assiged_network.strip()] = nic
        else:
            for assiged_network in mapping_networks.split(','):
                network_nic_mapping[assiged_network.strip()] = \
                    node_template['nics']
        return network_nic_mapping

    def add_user_assigned_ips_to_db(self, req, nodes, templates_name_dict,
                                    paas_network_name_dict,
                                    host_same_cidr_nets_assigned_ips):
        need_update_networks = set()
        used_ips_in_excel = set()
        assigned_networks = []
        # when tcf_scenario_id is 3, do not check vip for conflict
        check_paas_vip = self.tcf_scenario_id != '3'
        self.used_ips_from_table = self.get_table_used_ips(check_paas_vip)
        self.check_user_assigned_ips(
            req, nodes, templates_name_dict,
            paas_network_name_dict, host_same_cidr_nets_assigned_ips,
            used_ips_in_excel, assigned_networks, need_update_networks)

        self.__add_user_assigned_ips_to_db(
            req, need_update_networks, paas_network_name_dict, assigned_networks)

    def check_user_assigned_ips(
            self, req, nodes, templates_name_dict,
            paas_network_name_dict, host_same_cidr_nets_assigned_ips,
            used_ips_in_excel, assigned_networks, need_update_networks):
        for host_node in nodes:
            if not host_node.get('number'):
                msg = 'host number can not be empty for %s' % host_node.get(
                    'name')
                LOG.error(msg)
                raise HTTPBadRequest(msg)

            node_template = templates_name_dict[host_node['node_templates']]
            network_nic_mapping = self.get_network_assigned_interface(
                node_template)
            host_id = self._get_discovered_host_id(host_node['hostname'])
            host_interfaces_name_detail_dict = \
                self.get_host_interfaces_name_in_db(req, host_id)
            same_cidr_nets_assigned_ips = \
                host_same_cidr_nets_assigned_ips[host_node['name']]

            self.validate_assigned_ips_legality_in_all_network_planes(
                req, host_node, node_template, paas_network_name_dict,
                host_id, network_nic_mapping, same_cidr_nets_assigned_ips,
                used_ips_in_excel, assigned_networks, need_update_networks,
                host_interfaces_name_detail_dict)

    def validate_assigned_ips_legality_in_all_network_planes(
            self, req, host_node, node_template, paas_network_name_dict,
            host_id, network_nic_mapping, same_cidr_nets_assigned_ips,
            used_ips_in_excel, assigned_networks, need_update_networks,
            host_interfaces_name_detail_dict):
        for key in host_node:
            subnet_name, paas_network_detail = self.get_valid_network_detail(
                host_node, key, node_template, paas_network_name_dict)
            if not subnet_name or not paas_network_detail:
                continue
            user_assigned_ips = [utils.get_format_ip(ip)
                                 for ip in host_node[key].split(',')]

            same_cidr_net_ips_with_paas = self.get_same_cidr_net_ips_with_paas_nets(
                subnet_name, same_cidr_nets_assigned_ips, user_assigned_ips)
            if same_cidr_net_ips_with_paas:
                continue
            same_cidr_net_ip_with_tecs = self.db_api.get_same_cidr_net_ip_on_host(req.context, paas_network_detail['id'], host_id)  # noqa
            self.validate_assigned_ips_legality_in_single_network_plane(
                user_assigned_ips, paas_network_detail, host_id,
                used_ips_in_excel, subnet_name, same_cidr_net_ip_with_tecs)
            same_cidr_net_ips_with_paas.extend(user_assigned_ips)
            user_assigned_ips = list(set(user_assigned_ips))
            if host_id:
                host_assigned_ips = self.get_host_ip_assigned_to_network(
                    host_id, paas_network_detail['id'])
                user_assigned_ips = list(
                    set(user_assigned_ips) - set(host_assigned_ips))
                if not user_assigned_ips:
                    continue
                self.update_assigned_networks(
                    user_assigned_ips, paas_network_detail, network_nic_mapping,
                    host_interfaces_name_detail_dict, host_node,
                    assigned_networks)
            else:
                self.update_used_ips_for_network(
                    paas_network_detail, user_assigned_ips,
                    need_update_networks, subnet_name)

    def get_host_ip_assigned_to_network(self, host_id, network_id):
        host_assigned_networks = self.db_api.get_assigned_networks(filters={'host_id': host_id, 'network_id': network_id})  # noqa
        host_assigned_ips = [utils.get_format_ip(assigned_network['ip'])
                             for assigned_network in host_assigned_networks]
        return host_assigned_ips

    def get_host_interfaces_name_in_db(self, req, host_id):
        if not host_id:
            return {}
        host_interfaces = self.db_api.host_interfaces_get_all(
            req.context, filters={'host_id': host_id})
        host_interfaces_name_detail_dict = \
            utils.convert_list_data_to_dict_by_keys(
                ['name'], host_interfaces)['name']
        return host_interfaces_name_detail_dict

    def get_valid_network_detail(self, host_node, key,
                                 node_template, paas_network_name_dict):
        if 'ip' not in key or 'sto_mgt' in key:
            return None, {}
        if not host_node[key]:
            return None, {}
        subnet_name = self.get_subnet_name_by_node_ip_key(
            host_node.get('name'), key, node_template, paas_network_name_dict)
        if subnet_name not in paas_network_name_dict:
            return None, {}
        paas_network_detail = paas_network_name_dict[subnet_name]
        if not self.check_is_net_assigned(
                node_template, paas_network_detail['name']):
            return None, {}
        return subnet_name, paas_network_detail

    def validate_assigned_ips_legality_in_single_network_plane(
            self, user_assigned_ips, paas_network_detail, host_id, used_ips_in_excel, subnet_name, same_cidr_net_ip_with_tecs):  # noqa
        for ip in user_assigned_ips:
            utils.is_ip_in_ranges(ip, paas_network_detail['ip_ranges'],
                                  paas_network_detail['name'])
            if ip == same_cidr_net_ip_with_tecs:
                continue
            LOG.warning(f'user assigned ip for network {subnet_name} in excel is '
                        f'{ip}, but ip discovered from node is '
                        f'{same_cidr_net_ip_with_tecs}, they should be same, '
                        f'please check if there are some '
                        f'same cidr networks in template')
            self.check_ip_exist(ip, host_id)
            if ip in used_ips_in_excel:
                msg = f'more than one {ip} in excel, and they are ' \
                      f'assigned to different hosts'
                LOG.error(msg)
                raise HTTPBadRequest(msg)
            used_ips_in_excel.add(ip)

    def update_assigned_networks(
            self, user_assigned_ips, paas_network_detail,
            network_nic_mapping, host_interfaces_name_detail_dict,
            host_node, assigned_networks):
        if not user_assigned_ips:
            return
        assigned_interface_name = network_nic_mapping.get(
            paas_network_detail['name'])
        if assigned_interface_name not in host_interfaces_name_detail_dict:
            # TODO 临时跳过net_sto网络类型的网口检查，后面会有方案
            if self.is_skip_net_sto_interface(paas_network_detail):
                LOG.warning('net_sto interface check temporarily skip')
                return
            msg = "Interface '%s' not exist for host %s" % (
                assigned_interface_name, host_node['hostname'])
            LOG.error(msg)
            raise HTTPBadRequest(msg)

        assigned_interface = host_interfaces_name_detail_dict[
            assigned_interface_name]
        interface_id = assigned_interface['id']
        for ip in user_assigned_ips:
            assigned_networks.append({
                'ip': ip,
                'interface_id': interface_id,
                'network_id': paas_network_detail['id']
            })

    def update_used_ips_for_network(self, paas_network_detail, user_assigned_ips,
                                    need_update_networks, subnet_name):
        used_ips = ast.literal_eval(
            paas_network_detail['ip_ranges'][0]['used_ips'] or '[]')
        for ip in user_assigned_ips:
            used_ips.append({ip: ''})
        for ip_range in paas_network_detail['ip_ranges']:
            ip_range['used_ips'] = str(used_ips)
        need_update_networks.add(subnet_name)

    def __add_user_assigned_ips_to_db(self, req, need_update_networks,
                              paas_network_name_dict, assigned_networks):  # noqa
        for network_name in need_update_networks:
            paas_network_detail = paas_network_name_dict[network_name]
            used_ips = paas_network_detail['ip_ranges'][0]['used_ips']
            self.db_api.update_used_ips_to_ip_ranges(
                req.context, used_ips, paas_network_detail['id'])
        LOG.info('add excel node ip to assigned networks: %s', assigned_networks)
        self.db_api.add_assigned_networks(req.context, assigned_networks)

    # Started by AICoder, pid:i5d5cg4f761cabb1468d0a78b081b30e85e7ad85
    # TODO 临时跳过net_sto网络类型的网口检查，后面会有方案
    def is_skip_net_sto_interface(self, paas_network_detail):
        if self.tcf_scenario_id == '3':
            return False
        if paas_network_detail['network_type'] == 'STORAGE_DATA':
            return True
        return False
    # Ended by AICoder, pid:i5d5cg4f761cabb1468d0a78b081b30e85e7ad85

    def get_table_used_ips(self, check_paas_vip):
        try:
            LOG.info('get all table used ip')
            table_used_ip = self.db_api.get_table_used_ip(
                check_paas_vip=check_paas_vip)
            return table_used_ip
        except Exception as e:
            msg = 'get all table used ip before check ip exist failed: %s' % e
            LOG.error(msg)
            raise Exception(msg)

    def check_ip_exist(self, network_plane_ip, host_id):
        LOG.info('check whether ip: %s existed in table' % network_plane_ip)
        ignore_ips = set()
        # ignore paas ips on this host
        if host_id:
            ignore_ips = self.db_api.get_used_ips_from_ip_ranges_table(
                host_id=host_id)

        for table, ip_list in self.used_ips_from_table.items():
            used_ip_list = list(set(ip_list) - ignore_ips)
            if network_plane_ip in used_ip_list:
                msg = "the ip %s for %s already exist in %s." \
                      % (network_plane_ip, host_id, table)
                LOG.error(msg)
                raise Exception(msg)

    def get_same_cidr_net_ips_with_paas_nets(self, db_net_name,
                                             same_cidr_nets_assigned_ips,
                                             user_assigned_ips):
        same_cidr_net = ''
        for tmp_same_cidr_net in same_cidr_nets_assigned_ips:
            if db_net_name in tmp_same_cidr_net:
                # must can find same_cidr_net_ips_with_paas
                same_cidr_net_ips_with_paas = \
                    same_cidr_nets_assigned_ips[tmp_same_cidr_net]
                same_cidr_net = tmp_same_cidr_net
                break
        if same_cidr_net_ips_with_paas:
            if set(same_cidr_net_ips_with_paas) != \
                    set(user_assigned_ips):
                msg = '%s has same cidr with %s, ' \
                      'but their assigned ips are not equal.' \
                      '%s assigned ips: %s,' \
                      '%s assigned ips: %s' \
                      % (db_net_name, same_cidr_net,
                         db_net_name, same_cidr_net,
                         user_assigned_ips,
                         same_cidr_net_ips_with_paas)
                LOG.error(msg)
                raise HTTPBadRequest(msg)
        return same_cidr_net_ips_with_paas

    def check_is_net_assigned(self, node_template, network_name):
        nic_interface_dict = self.get_network_assigned_interface(
            node_template)
        return network_name in nic_interface_dict

    def get_db_net_name(self, excel_net_name):
        # such as
        # net_api_ip,net_api_ip_v6,net_iapi_ip,net_iapi_ip_v6
        # net_sto1_ip,net_sto1_ip_v6,net_sto2_ip,net_sto2_ip_v6
        # return net_api_v4,net_api_v6
        db_net_name = \
            excel_net_name.replace('_ip_', '_').replace('_ip', '_v4')
        return db_net_name

    def get_subnet_name_by_node_ip_key(self, node_name, node_ip_key,
                                       node_template, paas_network_name_dict):
        # 大规模场景6或融合版，管理面多子网时，各子网网段不同，通过三层路由打通，
        # 控制节点管理面网络名称为net_api，计算节点管理面网络名称不再是net_api，
        # 但节点配置中管理面地址key还是用net_api_ip或net_api_ip_v6。
        # 融合版overlay，支持net_iapi层三组网。
        if node_ip_key in [
                "net_api_ip", "net_api_ip_v6", "net_iapi_ip", "net_iapi_ip_v6"]:
            network_nic_dict = self.get_network_assigned_interface(
                node_template)
            mapping_networks = list(network_nic_dict.keys())
            return self._get_node_ip_key_associated_net_name(
                node_name, node_ip_key, mapping_networks, paas_network_name_dict)
        return self.get_db_net_name(node_ip_key)

    def _get_node_ip_key_associated_net_name(
            self, node_name, node_ip_key, mapping_networks, paas_network_name_dict):
        subnet_name: str = self.get_db_net_name(node_ip_key)
        net_name = node_ip_key.split('_ip')[0]
        if net_name in mapping_networks:
            return subnet_name
        # 从节点配置ip列名提取的网络名称不在节点模板映射网络中时，ip列名包含的是网络类型，
        # 从paas网络中查找分配到节点、类型相同、同ip栈的子网
        net_type = self.paas_net_to_tecs_dict[net_name]
        ip_version = "IPv6" if node_ip_key.endswith("_ip_v6") else "IPv4"
        for paas_network in paas_network_name_dict.values():
            if paas_network.get("name") in mapping_networks and \
                    paas_network.get("network_type") == net_type and \
                    paas_network.get("ip_version") == ip_version:
                LOG.info("host %s %s network name is %s",
                         node_name, node_ip_key, paas_network.get("name"))
                return paas_network.get("subnet_name")
        LOG.info("host %s %s not match any network in mapping networks %s",
                 node_name, node_ip_key, mapping_networks)
        return subnet_name

    def _check_bond(self, used_nics, host_name, nic_name_detail_dict,
                    interface_value, host_detail):
        bond_num = 0
        for key in ['bond_mode', 'bond_type', 'slaves']:
            if not interface_value[key]:
                msg = 'When make bond, %s can not be empty' % key
                LOG.error(msg)
                raise HTTPBadRequest(msg)
        slaves = interface_value['slaves']
        api_cmn.net_port_4_net_map_rule(host_detail['interfaces'], slaves)
        for slave in slaves:
            slave = slave.replace(' ', '')
            if slave in used_nics:
                msg = 'Nic %s has been used for other bond' % slave
                LOG.error(msg)
                raise HTTPBadRequest(msg)
            if slave not in nic_name_detail_dict:
                msg = 'Bond error,not find slave nic %s on host %s' % (
                    slave, host_name)
                LOG.error(msg)
                raise HTTPBadRequest(msg)
            if slave:
                bond_num += 1
        if bond_num < 1:
            msg = 'Bond slaves(%s) must be different nic,' \
                  'check on host %s' % (slaves, host_name)
            LOG.error(msg)
            raise HTTPBadRequest(msg)

    def set_bond_hosts_nics(self, req):
        node_templates = self.excel_data.get('node_templates', [])
        if not node_templates:
            LOG.info('no node templates in user config, no need to '
                     'set host nics')
            return
        templates_name_dict = utils.convert_list_data_to_dict_by_keys(
            ['name'], node_templates)['name']
        for host_node in self.excel_data.get('nodes', []):
            if host_node.get('hostname') in self.active_hosts_name:
                continue
            host_id = self._get_discovered_host_id(host_node.get('hostname'))
            if not host_id:
                continue
            origin_host_nics = self.db_api.host_interfaces_get_all(
                req.context, filters={'host_id': host_id})
            origin_nic_name_detail_dict = utils.convert_list_data_to_dict_by_keys(
                ['name'], origin_host_nics)['name']
            host_detail = self.db_api.column_host_get(
                req.context, host_id, 'interfaces')
            used_nics = self._extract_used_nics(
                host_detail, origin_nic_name_detail_dict)
            node_template = templates_name_dict[host_node['node_templates']]
            self._process_bond_nics(node_template, origin_nic_name_detail_dict,
                                    host_detail, host_node, req, used_nics)

    def _get_discovered_host_id(self, host_name):
        for host in self.host_list:
            if host['name'] == host_name:
                if not host['discover_mode']:
                    # 一键式扩容重构后会在主机发现之前先创建空信息主机记录
                    return ''
                return host['id']
        return ''

    def _extract_used_nics(self, host_detail, origin_nic_name_detail_dict):
        used_nics = set()
        for interface in host_detail['interfaces']:
            origin_interface_info = origin_nic_name_detail_dict[interface['name']]
            if origin_interface_info['type'] == 'bond':
                for nic in origin_interface_info['slaves']:
                    used_nics.add(nic)
        return used_nics

    def _process_bond_nics(self, node_template, origin_nic_name_detail_dict,
                           host_detail, host_node, req, used_nics):
        nics = node_template['nics']
        bond_members = node_template['bond_members']
        bond_modes = node_template['bond_modes']
        bond_lacp_modes = node_template['bond_lacp_modes']
        bond_types = node_template['bond_types']

        # 主机模板对应网口信息只有一行
        if not isinstance(nics, list):
            nics = [nics]
            bond_members = [bond_members]
            bond_modes = [bond_modes]
            bond_lacp_modes = [bond_lacp_modes]
            bond_types = [bond_types]

        for index, nic in enumerate(nics):
            if not bond_members[index]:
                continue
            nic_name = nic.replace(' ', '')
            origin_interface_info = origin_nic_name_detail_dict.get(nic_name)
            slaves = bond_members[index].replace(' ', '')
            bond_mode = bond_modes[index].replace(' ', '')
            lacp_mode = bond_lacp_modes[index].replace(' ', '')
            bond_type = bond_types[index].replace(' ', '')
            self.add_bond_to_db(bond_mode, bond_type, host_detail, host_node,
                                lacp_mode, nic_name, origin_nic_name_detail_dict,
                                origin_interface_info, req, slaves, used_nics)

    def add_bond_to_db(self, bond_mode, bond_type, host_detail,
                       host_node, lacp_mode, nic_name,
                       nic_name_detail_dict, origin_interface_info, req,
                       slaves, used_nics):
        host_id = host_detail['id']
        interface_value = {'name': nic_name,
                           'type': 'bond',
                           'slaves': slaves,
                           'bond_type': bond_type,
                           'host_id': host_id,
                           'bond_mode': bond_mode,
                           'lacp_mode': lacp_mode}
        for key in interface_value:
            if interface_value[key] in api_cmn.EMPTY_DATA:
                interface_value[key] = ''
        mode = (interface_value['bond_mode'] + ';'
                + interface_value['lacp_mode'] if
                interface_value['lacp_mode'] else
                interface_value['bond_mode'])
        interface_value['mode'] = mode
        interface_value['slaves'] = interface_value['slaves'].split(',')
        if not origin_interface_info:
            self._check_bond(used_nics, host_node['hostname'],
                             nic_name_detail_dict, interface_value, host_detail)
            LOG.info('add bond nic to db : %s' % interface_value)
            self.db_api.add_host_interface(
                req.context, {'pf_interface': interface_value})
        else:
            for key in ['bond_type', 'mode']:
                if interface_value[key] != origin_interface_info[key] \
                        or (set(interface_value['slaves'])
                            != set(origin_interface_info['slaves'])):
                    msg = 'Bond %s has been used, and excel bond ' \
                          'info different with db bond info.' \
                          'excel bond: (%s), db bond: (%s)' % \
                          (interface_value['name'],
                           interface_value, origin_interface_info)
                    LOG.warning(msg)

    def is_host_discoverd_by_pxe(self, req, host_id):
        host_detail = self.db_api.column_hosts_get(
            req.context, 'discover_mode', [host_id])[0]
        return host_detail.get('discover_mode', '') == 'PXE'


class ScaleOutSilenceExcel(SilenceExcel):
    def excel_apply(self):
        global_config = self.db_api.global_config_get(self.req.context)
        self.tcf_scenario_id = global_config.get('tcf_scenario_id')
        self.host_list, self.target_excel_nodes = self.check_node_config()
        self.assign_node_type()
        self.add_hosts_to_clusters()
        self.update_hosts_trunk_info()
        self.set_bond_hosts_nics(self.req)
        self.update_networks(self.req, self.default_cluster_id)
        # 场景3跳过自动映射
        if self.tcf_scenario_id != '3' and self.excel_data.get('networks'):
            self.adapt_cluster_ssh_hosts()
        self.assigned_ips_for_nodes(self.req)
        self._convert_paas_excel_net_type()

    def update_networks(self, req, default_cluster_id):
        if not self.excel_data.get('networks'):
            LOG.info('no networks in user config, no need to update')
            return
        format_networks = self.get_format_networks_info(self.excel_data)
        LOG.info("format_networks: %s" % format_networks)
        self.check_fusion_nodes_ip(req, format_networks)
        sub_name_net_dict = {}
        for network in format_networks:
            if network['network_type'] not in api_cmn.PAAS_SUPPORT_NET_TYPE:
                continue
            cidr = network['ip_ranges'][0]['cidr']
            if not cidr:
                continue
            ip_version = utils.get_ip_version(cidr)
            network['subnet_name'] = network['name'] + '_' + ip_version[2:]
            sub_name_net_dict[network['subnet_name']] = network
        LOG.info("sub_name_net_dict: %s" % sub_name_net_dict)

        routing_net_dict = self.get_network_need_add_temp_route(
            sub_name_net_dict)
        LOG.info("routing_net_dict: %s" % routing_net_dict)
        self.config_new_management_static_route(routing_net_dict)

        origin_networks = self.get_db_paas_networks(req)
        LOG.info("paas origin_networks: %s" % origin_networks)
        changed_networks = []
        for origin_network in origin_networks:
            # 扩容模板中的子网不在数据库中
            if not sub_name_net_dict.get(origin_network['subnet_name']):
                continue
            origin_used_ips = origin_network['ip_ranges'][0]['used_ips']
            new_network = sub_name_net_dict[origin_network['subnet_name']]
            for ip_range in new_network['ip_ranges']:
                ip_range['used_ips'] = origin_used_ips
            if self.is_original_network_with_used_vips(
                    origin_network['ip_ranges']) or self.tcf_scenario_id != '3':
                LOG.info('original network has used vips, or tcf_scenario_id '
                         'is not 3, ip ranges can be updated')
                origin_network['ip_ranges'] = new_network['ip_ranges']
            origin_network['cluster_id'] = self.cluster_id
            changed_networks.append(origin_network)
            del sub_name_net_dict[origin_network['subnet_name']]
        LOG.info("after the repeated networks are removed,"
                 " sub_name_net_dict: %s" % sub_name_net_dict)

        api_cmn.valid_cluster_networks(
            changed_networks + list(sub_name_net_dict.values()))
        # db 的network update会检查已分配ip是否在新范围
        self.update_networks_for_scale_out(req, changed_networks)
        for add_net in sub_name_net_dict.values():
            if add_net['network_type'] not in [
                    'STORAGE_DATA', 'MANAGEMENT', 'PUBLICAPI']:
                msg = "Don't support network type when scale paas and " \
                      "add new nets/subnets, new nets/subnets: %s" % add_net
                LOG.error(msg)
                raise HTTPBadRequest(msg)
        self.net_obj.add_paas_networks_to_db(
            req, self.cluster_id, sub_name_net_dict.values(),
            default_cluster_id, self.tcf_scenario_id)

    def update_networks_for_scale_out(self, req, changed_networks):
        for network in changed_networks:
            LOG.info('update network info to db %s' % network)
            ip_ranges = network["ip_ranges"]
            api_cmn.valid_ip_ranges_params(None, ip_ranges)
            self.db_api.network_update(req.context, network['id'], network)
        LOG.info('update change network successful')

    def config_new_management_static_route(self, subnet_dict):
        mgnt_subnet_dict = self.filter_mgnt_subnet(subnet_dict)
        if len(mgnt_subnet_dict) == 0:
            LOG.info("no new management network need to add router")
            return
        keystone_config = api_cmn.get_keystone_config_with_ip()
        keystone_client = self.get_keystone_client(keystone_config)
        project = keystone_config.get('project')
        token_info = keystone_client.get_token_info_tecs_component(
            component_type='paas', project=project)
        LOG.info("msb token_info %s" % token_info)
        paas_client = paasclient.PaaSClient(
            token_info['ip'], token_info['port'], use_ssl=True, insecure=True)
        try:
            body = {"routers": []}
            routes = body["routers"]
            for net in mgnt_subnet_dict.values():
                routes.append({"destination": net['ip_ranges'][0]['cidr'],
                               "nexthop": "net_api"})
            LOG.info("add routes body: %s" % body)
            paas_client.add_routers(body)
            return
        except Exception as e:
            msg = "add route failed: %s" % utils.exception_to_str(e)
            LOG.exception(msg)
            raise Exception(msg)

    def get_network_need_add_temp_route(self, sub_name_net_dict):
        unused_networks = self._get_scale_out_networks_unused()
        LOG.info(f"unused networks: {unused_networks}")
        routing_net_dict = {}
        for subnet_name, network in sub_name_net_dict.items():
            if network['name'] in unused_networks:
                routing_net_dict[subnet_name] = network
                LOG.info(f"add network {network['name']} for routing")
        return routing_net_dict

    def get_scale_out_hosts(self, template_nodes):
        scale_out_hosts = []
        for node in template_nodes:
            hostnames = node.get('hostname') or node.get('name')
            if hostnames not in self.active_hosts_name:
                scale_out_hosts.append(node)
        return scale_out_hosts

    def _get_scale_out_networks_unused(self):
        scale_out_hosts = self.get_scale_out_hosts(
            self.excel_data.get('nodes', []))

        node_templates = self.excel_data.get('node_templates', [])
        templates_name_dict = utils.convert_list_data_to_dict_by_keys(
            ['name'], node_templates)['name']

        scale_out_networks = set()
        for host in scale_out_hosts:
            node_template_name = host.get('node_templates', '')
            host_node_template = templates_name_dict.get(
                node_template_name, {})
            if not host_node_template:
                LOG.info('host {} does not config node_templates'.format(host))
                continue
            mapping_networks = self._get_mapping_networks(host_node_template)
            scale_out_networks.update(mapping_networks)
        LOG.info(f"scale out host configed networks: {scale_out_networks}")
        unused_networks = set()
        for network in scale_out_networks:
            if self.check_network_used_by_hosts(network):
                LOG.info(f"network {network} is used by hosts")
            else:
                LOG.info(f"network {network} is not used by hosts")
                unused_networks.add(network)
        LOG.info(f"unused networks: {unused_networks}")
        return unused_networks

    def _get_mapping_networks(self, node_template):
        network_interfaces = set()
        mapping_networks = node_template['mapping_networks']
        if isinstance(mapping_networks, str):
            mapping_networks = [mapping_networks]
        for index in range(len(mapping_networks)):
            for network_interface in mapping_networks[index].split(','):
                if not network_interface:
                    continue
                network_interfaces.add(network_interface)
        return network_interfaces

    def check_network_used_by_hosts(self, network_name):
        network_id = self._get_network_id_by_name(network_name)
        if not network_id:
            LOG.warning("network %s not found", network_name)
            return False

        assigned_networks = self.db_api.get_assigned_networks_by_network_id(
            self.req.context, network_id)
        return len(assigned_networks) > 0

    def _get_network_id_by_name(self, network_name):
        columns = ['id', 'name']
        networks = self.db_api.column_networks_get(
            self.req.context, columns,
            filters={
                'name': network_name,
                'cluster_id': self.cluster_id,
                'deleted': False,
            }
        )
        if networks:
            return networks[0]['id']
        return None
