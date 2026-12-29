# coding=utf-8
import copy
import netaddr
import logging
from webob.exc import HTTPForbidden

import daisy.db
import daisy.registry.client.v1.api as registry
from paas_lcm.common import utils
from paas_lcm.api import common as api_cmn
from paas_lcm.api.backends import common as paas_cmn
from paas_lcm.common import exception


LOG = logging.getLogger(__name__)


class NetworkCommon(object):
    def __init__(self, context):
        self.req_context = context
        self.db_api = daisy.db.get_api()

    def get_host_interfaces_exclude_ovs_bond(self, host_info):
        '''
        get tecs network configuration information on the host interfaces.
        will delete vf configuration on interfaces.
        will filter out none linux bond,
        or bond type was ovs, but bond name was not start with 'br-DY'.
        '''
        interfaces = host_info['interfaces']
        interfaces_of_all = []
        for interface in interfaces:
            interface_name = str(interface['name'])
            if interface['type'] == "bond":
                # don't apply bond for dataplane
                # ECNO: 614008641608
                if (interface['bond_type'] in ("ovs", "dvs/sr-iov/ovs")
                        and not interface_name.startswith("br-DY")):
                    continue
            interfaces_of_all.append(interface)
        return interfaces_of_all

    def get_host_config_id_meta_dict(self, task=None):
        '''
        If the host was recorded in the database, the dictionary format data
        will be returned, otherwise return {}.
        host_config = {'host_id': '', 'host_interfaces': "[{port1}, {port2}]"}
        '''

        filter = {}
        hosts_real_config = self.db_api.host_config_list(
            self.req_context, filter)
        real_config_id_meta_dict = {}
        for config in hosts_real_config:
            host_id = config['host_id']
            real_config_id_meta_dict[host_id] = config

        if task:
            real_config_id_meta_dict.update({'task': task})

        return real_config_id_meta_dict

    def del_interfaces_deployment_netplane_info(self, host_interfaces):
        '''
        Filter to delete deployment netplane information in host_interfaces.
        '''
        for interface in host_interfaces:
            assigned_nets = interface.get('assigned_networks', [])
            for net in assigned_nets[:]:
                if net['network_type'] == "DEPLOYMENT":
                    assigned_nets.remove(net)
                    break

    def _check_discvd_netmask_by_network(self, discovered_ip_item, network):
        host_ip = discovered_ip_item.get('ip', None)
        host_ip_netmask = discovered_ip_item.get('netmask', None)
        if not host_ip_netmask:
            return

        for ip_range in network.get('ip_ranges', None):
            if (ip_range.get('cidr')
                    and utils.is_ip_in_cidr(host_ip, ip_range['cidr'])
                    and str(netaddr.IPNetwork(
                        ip_range['cidr']).netmask) != host_ip_netmask):
                msg = "The ip %s is in cidr range %s, " \
                      "but netmask is different." \
                      "please modify the %s netmask." \
                      % (host_ip, ip_range.get('cidr'), network['name'])
                # To support the net_iapi plane to
                # cross different cidr network segments,
                # netmask is not checked.
                # Temporary Solution
                # LOG.error(msg)
                # raise HTTPForbidden(explanation=msg)
                LOG.info(msg)

    # Map netplanes for Ips found on vlan interface
    def check_vlan_nic_and_join_vlan_network(self, host_meta, networks):
        """
        vlan_parent_iface_list:[
                {'enp3s0': {'name': 'net_api', 'ip': '192.168.0.10',
                            'network_type': 'MANAGEMENT', 'network_id': ''}
                }
            ]
        """
        vlan_parent_iface_list = []
        host_name = host_meta['name']
        LOG.info('start check nic and update vlan network for host %s' % host_name)
        interfac_list = host_meta.get('interfaces', [])
        for interface_info in interfac_list:
            if interface_info['type'] != 'vlan' or not interface_info.get('ip_list'):
                continue

            nic_name, vlan_id = self._parse_vlan_interface_name(interface_info['name'])
            networks_has_mapped = self._get_mapped_networks(interfac_list, nic_name)
            network_config = self._process_network_config(
                interface_info, networks, networks_has_mapped, vlan_id, nic_name)
            if network_config:
                vlan_parent_iface_list.extend(network_config)
        return vlan_parent_iface_list

    def _parse_vlan_interface_name(self, interface_name):
        nic_and_vlan = interface_name.split('.')
        nic_name = nic_and_vlan[0]

        if len(nic_and_vlan) >= 2:
            vlan_id = nic_and_vlan[1]
        else:
            vlan_id = None
        return nic_name, vlan_id

    def _get_mapped_networks(self, interfac_list, nic_name):
        networks_has_mapped = []
        used_assign_nets = []
        for tmp_iface in interfac_list:
            if tmp_iface['name'] == nic_name:
                used_assign_nets = tmp_iface.get('assigned_networks', [])
        for assign_nets in used_assign_nets:
            if assign_nets.get('network_id'):
                networks_has_mapped.append(assign_nets['network_id'])
        return networks_has_mapped

    def _process_network_config(self, interface_info, networks,
                                networks_has_mapped, vlan_id, nic_name):
        exclude_networks_type = ['EXTERNAL', 'DATAPLANE']
        iface_list = []
        for network in networks:
            if (network['network_type'] in exclude_networks_type
                    or network['id'] in networks_has_mapped):
                continue
            ip_ranges = network.get('ip_ranges', None)
            if not ip_ranges:
                continue

            for ip_item in interface_info.get('ip_list', []):
                host_ip = ip_item.get('ip', None)
                if not host_ip:
                    continue
                if not utils.is_ip_in_ranges(host_ip, ip_ranges):
                    continue
                if not self._validate_vlan_id(host_ip, interface_info['name'],
                                              network, vlan_id):
                    continue
                self._check_discvd_netmask_by_network(ip_item, network)
                iface_list.append({nic_name: {'name': network['name'], 'ip': host_ip,
                                              'network_type': network['network_type'],
                                              'network_id': network['id']}})
        return iface_list

    def _validate_vlan_id(self, host_ip, interface_name, network, vlan_id):
        if vlan_id is None:
            return True

        network_vlan_id = api_cmn.get_network_vlan(network, host_ip)
        if vlan_id != network_vlan_id:
            msg = ("Discovered ip %s on vlan nic %s is "
                   "in network %s, but network vlan is %s" % (
                       host_ip, interface_name, network['name'], network_vlan_id))
            LOG.error(msg)
            raise HTTPForbidden(explanation=msg)
        return True

    # Map netplanes for Ips found on physical interface
    # Note: auto maping network ip don't need check_ip_exist, because ip is
    # come from db so use add_assigned_networks instead of host_upate
    def check_bond_or_ether_nic_and_join_network(
            self, req_context, host_meta, networks, vlan_parent_iface_list):
        host_name = host_meta['name']
        interfac_list = host_meta.get('interfaces') or []
        add_assigned_networks = []
        for interface_info in interfac_list:
            if interface_info['type'] == 'vlan':
                continue

            nic_name = interface_info['name']

            # Step1: If this is parent, calc add_assigned_networks for IPs on
            # its vlan ifaces.

            # vlan_parent_iface_list = [{u'ens4f1': {'network_id': u'xxx',
            #     'ip': u'2020:abc::11', 'name': u'MANAGEMENT',
            #     'network_type': u'MANAGEMENT'}}]
            for nic in vlan_parent_iface_list:
                if list(nic.keys())[0] == nic_name:
                    assigned_network = list(nic.values())[0]
                    assigned_network['interface_id'] = interface_info['id']
                    LOG.info("Auto mapping netplane on the nic %s of host %s: %s",
                             nic_name, host_name, assigned_network)
                    add_assigned_networks.append(assigned_network)

            # Step2: Calc add_assigned_networks for IPs on this iface itself.

            # Exclude networks named EXTERNAL, OUTBAND and networks that
            # already mapped.
            exclude_networks_type = ['EXTERNAL', 'DATAPLANE']
            networks_has_mapped = []
            used_assign_nets = interface_info.get('assigned_networks', [])
            for assign_nets in used_assign_nets:
                if assign_nets.get('network_id'):
                    networks_has_mapped.append(assign_nets['network_id'])

            for network in networks:
                if (network['network_type'] in exclude_networks_type
                        or network['id'] in networks_has_mapped):
                    continue
                ip_ranges = network.get('ip_ranges', None)
                if not ip_ranges:
                    continue

                # ip_list comes from host_interface_ips table
                for ip_item in interface_info.get('ip_list', []):
                    host_ip = ip_item.get('ip', None)
                    if not host_ip:
                        continue
                    # SSH paas controller nodes with paas vip,
                    # and vip not in ip_ranges
                    ip_in_ranges = \
                        utils.is_ip_in_ranges(host_ip, ip_ranges)
                    if not ip_in_ranges:
                        continue
                    self._check_discvd_netmask_by_network(ip_item, network)
                    assigned_network = {
                        'interface_id': interface_info['id'],
                        'network_id': network['id'],
                        'ip': host_ip}
                    LOG.info("Auto mapping netplane on the nic %s of host %s:"
                             "%s" % (nic_name, host_name, assigned_network))
                    add_assigned_networks.append(assigned_network)

        if add_assigned_networks:
            self.db_api.add_assigned_networks(
                req_context, add_assigned_networks)
            LOG.info("add the host %s assigned_network successful" %
                     host_name)

    def add_ssh_host_to_cluster_and_assigned_network(self, req_context,
                                                     networks, host_meta):
        networks = [net for net in networks
                    if net.get("network_type", None)
                    and net["network_type"] != "DEPLOYMENT"]
        if not host_meta.get('interfaces', None):
            LOG.info("No interfaces in host %s." % host_meta['name'])
            return
        father_vlan_list = \
            self.check_vlan_nic_and_join_vlan_network(host_meta, networks)
        self.check_bond_or_ether_nic_and_join_network(
            req_context, host_meta, networks, father_vlan_list)

    # add_ssh_host_to_cluster_and_assigned_network只映射指定集群的网络
    # 自动映射流程完善, 补充映射和已映射网络具有相同(cidr, vlan)且未映射过的网络
    def auto_assigned_network_for_ssh_host(self, req_context, networks,
                                           host_meta_detail):
        def get_network_cidr_vlan_by_ip(net_detail, ip):
            cidr_vlan = ('', '')
            for ip_range in net_detail.get('ip_ranges'):
                if utils.is_ip_in_cidr(ip, ip_range['cidr']):
                    vlan = ip_range['vlan_id'] or net_detail['vlan_id'] or ''
                    cidr_vlan = (ip_range['cidr'], vlan)
            return cidr_vlan

        columns = ['ip_ranges', 'id', 'name', 'vlan_id']
        networks_detail = self.db_api.column_networks_get(
            req_context, columns)
        net_id_detail_dict = utils.convert_list_data_to_dict_by_keys(
            ['id'], networks_detail)['id']
        interface_list = host_meta_detail.get('interfaces', [])
        has_assigned_net = set()
        cidr_vlan_assigned_net_dict = {}
        for interface in interface_list:
            for assigned_net in interface.get('assigned_networks'):
                if not assigned_net.get('ip'):
                    continue
                net_detail = net_id_detail_dict[assigned_net['network_id']]
                has_assigned_net.add(assigned_net['network_id'])
                cidr_vlan = get_network_cidr_vlan_by_ip(
                    net_detail, assigned_net['ip'])
                assigned_net['interface_id'] = interface['id']
                cidr_vlan_assigned_net_dict[cidr_vlan] = assigned_net

        # begin auto assigned net for cur cluster networks
        need_add_assigned_networks = []
        for cur_cluster_net in networks:
            if cur_cluster_net['id'] in has_assigned_net:
                continue
            for ip_range in cur_cluster_net.get('ip_ranges'):
                vlan = ip_range['vlan_id'] or cur_cluster_net['vlan_id'] or ''
                cidr_vlan = (ip_range['cidr'], vlan)
                if cidr_vlan not in cidr_vlan_assigned_net_dict:
                    continue
                assinged_net = cidr_vlan_assigned_net_dict[cidr_vlan]
                if ip_range['start'] and ip_range['end']:
                    if not utils.ip_is_in_range(
                            assinged_net['ip'], ip_range['start'],
                            ip_range['end']):
                        continue
                # 复用ip
                need_add_assigned_networks.append(
                    {'ip': assinged_net['ip'],
                     'interface_id': assinged_net['interface_id'],
                     'network_id': cur_cluster_net['id']})
                has_assigned_net.add(cur_cluster_net['id'])
                break
        LOG.info("auto adapt networks for host %s is: %s"
                 % (host_meta_detail['name'], need_add_assigned_networks))
        self.db_api.add_assigned_networks(req_context, need_add_assigned_networks)

    def get_iface_assigned_networks_dict(
            self, host_interfaces, iface_name=None):
        iface_asgn_nets_dict = {}
        for interface in host_interfaces:
            asgn_nets = interface.get('assigned_networks') or []
            if iface_name and interface['name'] == iface_name:
                return {interface['name']: asgn_nets}
            else:
                iface_asgn_nets_dict[interface['name']] = asgn_nets
        return iface_asgn_nets_dict

    # add new assigned_network to real host_config
    def update_existed_ip_to_hosts_config(
            self, host_id, host_interfaces, real_host_interfaces):
        '''
        type(real_host_interfaces) = dict
        '''
        tmp_real_host_interfaces = copy.deepcopy(real_host_interfaces)
        real_ifac_asgn_nets_dict = self.get_iface_assigned_networks_dict(
            real_host_interfaces)
        ifac_asgn_nets_dict = self.get_iface_assigned_networks_dict(
            host_interfaces)
        host_interface_updated = False
        for interface in host_interfaces:
            port_name = interface['name']
            ip_list = interface.get('ip_list', [])
            if not ip_list:
                continue

            assigned_nets, real_assigned_nets = self.get_assigned_nets(
                interface, ifac_asgn_nets_dict, real_ifac_asgn_nets_dict)
            add_asgn_nets = self.gen_add_asgn_nets(
                assigned_nets, real_assigned_nets, ip_list)

            if add_asgn_nets:
                # should update existed netplane config to hosts_config table.
                for real_interface in tmp_real_host_interfaces:
                    if port_name == real_interface['name']:
                        real_interface['assigned_networks'].extend(add_asgn_nets)
                        host_interface_updated = True
                        break

        if host_interface_updated:
            LOG.info("update '%s' config to hosts_config." % host_id)
            meta = {'host_interfaces': str(tmp_real_host_interfaces),
                    'host_id': host_id}
            self.db_api.host_config_update(self.req_context, host_id, meta)

    def get_assigned_nets(self, interface, ifac_asgn_nets_dict, real_ifac_asgn_nets_dict):  # noqa
        port_name = interface['name']
        if interface['type'] == 'vlan':
            LOG.info('netplane config stored in parent ether/bond port')
            port_name = interface['name'].split('.')[0]
            # redefine this two variables for vlan port,
            # get parent port config
            assigned_nets = ifac_asgn_nets_dict.get(port_name) or []
            real_assigned_nets = real_ifac_asgn_nets_dict.get(port_name) or []
        else:
            assigned_nets = interface.get('assigned_networks', [])
            real_assigned_nets = real_ifac_asgn_nets_dict.get(port_name) or []
        return assigned_nets, real_assigned_nets

    def gen_add_asgn_nets(self, assigned_nets, real_assigned_nets, ip_list):
        tmp_assigned_nets = {net['ip']: net for net in assigned_nets}
        tmp_real_assigned_nets = {net['ip']: net for net in real_assigned_nets}

        add_asgn_nets = []
        for ip_config in ip_list:
            existed_ip = ip_config['ip']
            if existed_ip not in tmp_assigned_nets:
                continue

            if existed_ip not in tmp_real_assigned_nets:
                add_asgn_nets.append(tmp_assigned_nets[existed_ip])
                continue

            if existed_ip in tmp_real_assigned_nets:
                real_network_name = tmp_real_assigned_nets[existed_ip]['name']
                network_name = tmp_assigned_nets[existed_ip]['name']
                if network_name != real_network_name:
                    add_asgn_nets.append(tmp_assigned_nets[existed_ip])
        return add_asgn_nets

    def get_cluster_networks_detail(self, req_context, cluster_id=None):
        try:
            params = {}
            networks = registry.get_networks_detail(req_context, cluster_id,
                                                    **params)
        except Exception as e:
            msg = "Get cluster %s networks failed: %s" \
                  % (cluster_id, utils.exception_to_str(e))
            LOG.exception(msg)
            raise Exception(msg)
        return networks

    def get_daisy_assigned_network_cidrs(self,
                                         req_context,
                                         network_type='MANAGEMENT'):
        """
        Author: Tan.linfeng Date: June,9,2022 created
        Details: Get cidr list allocated to the daisy host with specified
        network type
        result: ['192.168.1.0/24']
        """
        daisy_mgnt_ip = paas_cmn.get_local_mgnt_ip()
        current_daisy_host = paas_cmn.get_current_daisy_host(
            req_context, daisy_mgnt_ip)
        cidr_list = []
        for interface in current_daisy_host.get('interfaces', []):
            for assigned_network in interface.get('assigned_networks', []):
                if assigned_network['network_type'] != network_type:
                    continue
                network_id = assigned_network['network_id']
                LOG.info('Get cidr info for network {}'.format(network_id))
                columns = ['ip_ranges', 'id', 'name', 'network_type']
                network_list = self.db_api.column_networks_get(
                    req_context, columns, networks_id=[network_id])
                if not network_list:
                    msg = 'Can not find network with id {}'.format(network_id)
                    LOG.error(msg)
                    raise Exception(msg)
                network_info = network_list[0]
                subnets = network_info.get('ip_ranges', [])
                LOG.info('Get subnets info {}, and assigned ip is '
                         '{}'.format(subnets, assigned_network['ip']))
                for subnet in subnets:
                    if utils.is_ip_in_cidr(assigned_network['ip'], subnet['cidr']):
                        cidr_list.append(subnet['cidr'])
        LOG.info('Get daisy host cidr list of specified network type: '
                 '{}'.format(cidr_list))
        return cidr_list

    def get_daisy_routes_for_ssh_host(self, host_detail,
                                      mgnt_networks,
                                      daisy_management_cidrs):
        # host_detail key {id, name, interfaces}
        # daisy_management_cidrs daisy master management cidrs
        # mgnt_networks all MANAGEMENT network,
        # key {'ip_ranges', 'id', 'name', 'vlan_id'}
        LOG.info('Begin to get daisy return routes for '
                 'ssh host %s' % host_detail["id"])
        host_daisy_routes = []
        host_mgnt_ip_info = api_cmn.get_all_management_ip(
            host_detail, is_throw_exception=False)
        if not host_mgnt_ip_info:
            LOG.warning('Failed to adapt management netplane for ssh host %s'
                        % host_detail["id"])
            return host_daisy_routes
        for host_mgnt_ip in host_mgnt_ip_info:
            ip_matched_subnet =\
                api_cmn.get_matched_subnet_according_assigned_ip(
                    host_mgnt_ip, mgnt_networks)
            matched_cidr = ip_matched_subnet['cidr']
            # 网产品场景, daisy主机在同栈上可能配置不同cidr的管理面,
            # 分别用于对接ceph和paas集群
            if matched_cidr in daisy_management_cidrs:
                LOG.info('Current matched cidr %s for management ip %s'
                         ' exists in daisy management cidrs, do not need to'
                         ' config daisy return route.'
                         % (matched_cidr, host_mgnt_ip))
                continue

            matched_gateway = ip_matched_subnet['gateway']
            # cpaas纳管时, daisy主机对调用外部脚本进行管理面网络改造,
            # 改造的管理面ip信息不会入库, 获取不到对应的管理面cidr.
            # 此时若ssh主机的管理面和改造的cidr互通, 数据库没有记录会导致daisy认为
            # 该ssh主机跨三层, 从而去检查网关信息.
            # 为了兼容该场景, 平面网关信息不存在时不报错, 直接跳过更新回程路由的过程
            if not matched_gateway:
                msg = ('The host has different management cidr %s with'
                       ' daisy host %s, but daisy return route can not'
                       ' get a valid gateway.'
                       % (matched_cidr, daisy_management_cidrs))
                LOG.warning(msg)
                continue

            matched_ip_version = utils.get_ip_version(matched_cidr)
            for daisy_cidr in daisy_management_cidrs:
                daisy_cidr_ip_version = utils.get_ip_version(daisy_cidr)
                if daisy_cidr_ip_version != matched_ip_version:
                    continue

                daisy_route = {'cidr': daisy_cidr,
                               'gateway': matched_gateway}
                if daisy_cidr_ip_version == 'IPv6':
                    nic_name = host_mgnt_ip_info[host_mgnt_ip]
                    daisy_route['interface_name'] = \
                        (nic_name + '.' + ip_matched_subnet['vlan_id']
                         if ip_matched_subnet['vlan_id'] else nic_name)

                if daisy_route not in host_daisy_routes:
                    host_daisy_routes.append(daisy_route)

        LOG.info('Get host daisy routes successfully, the daisy return'
                 ' routes are %s' % host_daisy_routes)
        return host_daisy_routes

    # 主机自动映射之后, 需要将三层daisy的回程路由记录到daisy_routes中,
    # 避免操作外部路由时误删.
    # 由于管理面不支持改配cidr, 因此目前daisy的回程路由只考虑增加,
    # 不需要考虑更新和删除, 删除意味着daisy主机不再存在
    def update_daisy_routes_for_ssh_host(self, host_detail,
                                         mgnt_networks,
                                         daisy_management_cidrs,
                                         real_daisy_routes):
        """
        daisy_routes will be generated and recorded in table hosts_config
        for ssh-discovered host
        """

        LOG.info('Daisy routes need to be generated and written into'
                 ' daisy_routes for ssh-discovered host when adapting '
                 'cluster hosts netplanes.')

        host_daisy_routes = self.get_daisy_routes_for_ssh_host(
            host_detail, mgnt_networks, daisy_management_cidrs)
        is_daisy_routes_changed = False
        for daisy_route in host_daisy_routes:
            if daisy_route not in real_daisy_routes:
                is_daisy_routes_changed = True
                real_daisy_routes.append(daisy_route)

        if is_daisy_routes_changed:
            host_config_meta = {'host_id': host_detail['id'],
                                'daisy_routes': str(real_daisy_routes)}
            self.db_api.host_config_update(
                self.req_context, host_detail['id'], host_config_meta)
        LOG.info('Update daisy routes for ssh host successfully.')

    def adapt_cluster_ssh_hosts_netplanes(self, **params):
        cluster_id = params['cluster_id']
        hosts_id = params.get('hosts_id') or None
        LOG.info("Begin to adapt netplanes for cluster %s and hosts %s"
                 % (cluster_id, hosts_id))
        try:
            column = 'id,name,node_type,discover_mode,interfaces'
            filters = {'cluster_id': cluster_id}
            hosts = self.db_api.column_hosts_get(
                self.req_context, column, hosts_id=hosts_id, filters=filters)
            if not hosts:
                msg = "Can't find hosts"
                LOG.info(msg)
                return
            # cluster2 can auto mapping after cluster1 auto mapping.
            networks = self.get_cluster_networks_detail(
                self.req_context, cluster_id)
            all_networks = registry.get_networks_detail(self.req_context)
            host_config_id_meta_dict = self.get_host_config_id_meta_dict()
            for host in hosts:
                if host.get('discover_mode', None) != 'SSH':
                    continue
                LOG.info("Adapt netplanes for host %s(id:%s)"
                         % (host['name'], host['id']))
                self.add_ssh_host_to_cluster_and_assigned_network(
                    self.req_context, networks, host)
                self.auto_assigned_network_for_ssh_host(
                    self.req_context, networks, host)
                host_real_config = \
                    host_config_id_meta_dict.get(host['id']) or {}
                LOG.info('add or update host config to hosts_config table.')
                # when auto assigned ip, we don't known
                # if static routes have been apply(ssh not found it),
                # so apply it in apply_network(_config_static_route_for_hosts)
                host_config = paas_cmn.get_host_network_config(
                    self.req_context, host, cluster_id,
                    all_networks, need_routes=False)
                host_interfaces = self.get_host_interfaces_exclude_ovs_bond(
                    host_config)
                self.del_interfaces_deployment_netplane_info(host_interfaces)
                # when update data to real host_config,
                # it not include route_info here

                if not host_real_config:
                    LOG.info("add '%s' config to hosts_config." % host['name'])
                    meta = {'host_interfaces': str(host_interfaces),
                            'host_id': host['id']}
                    host = self.db_api.host_get(
                        self.req_context, meta['host_id'])
                    LOG.info(
                        'Will add configuration of host %s.' % host['name'])
                    self.db_api.host_config_add(self.req_context, meta)
                else:
                    real_host_interfaces = \
                        eval(host_real_config.get('host_interfaces') or '[]')
                    LOG.info('update host "%s" config info.' % host['name'])
                    self.update_existed_ip_to_hosts_config(
                        host['id'], host_interfaces, real_host_interfaces)

            # update_daisy_routes_for_ssh_host depends on assigned_network.
            # The hosts information obtained above is missing assigned_network.
            # It is necessary to re-obtain the interface information of
            # the host when adding daisy routes.
            column = 'id,name,interfaces'
            filters = {'cluster_id': cluster_id}
            hosts = self.db_api.column_hosts_get(
                self.req_context, column, hosts_id=hosts_id, filters=filters)
            mgnt_networks = paas_cmn.get_all_mgmnt_networks(all_networks)
            daisy_management_cidrs = \
                self.get_daisy_assigned_network_cidrs(self.req_context)
            for host in hosts:
                host_real_config = \
                    host_config_id_meta_dict.get(host['id']) or {}
                real_daisy_routes = eval(
                    host_real_config.get('daisy_routes') or '[]')
                self.update_daisy_routes_for_ssh_host(
                    host, mgnt_networks, daisy_management_cidrs,
                    real_daisy_routes=real_daisy_routes)

            msg = 'Adapt ssh hosts netplanes OK.'
            LOG.info(msg)
            return {'result': msg}
        except Exception as e:
            msg = "Adapt cluster ssh hosts netplane failed: %s" % \
                  utils.exception_to_str(e)
            LOG.exception(msg)
            raise Exception(msg)

    def get_vips_by_network_types(
            self, network_type_list, role_name, cluster_id):
        role_detail = self.db_api.get_role_detail_by_name(
            self.req_context, role_name, cluster_id)
        role_id = role_detail['id']
        network_id_vip_dict = {}
        networks_detail = self.get_cluster_networks_detail(
            self.req_context, cluster_id)
        # networks_detail = daisy_cmn.get_cluster_networks_detail(req)
        vips = self.db_api.vips_get(self.req_context, {})
        for net in networks_detail:
            if net.get('network_type') not in network_type_list:
                continue
            for vip in vips:
                if (getattr(vip, "network_id", "") == net["id"]
                        and getattr(vip, "role_id", "") == role_id):
                    net_vip = getattr(vip, "vip", "").lower()
                    if not net_vip:
                        break
                    net_mask = api_cmn.get_network_netmask(net, net_vip)
                    net_mask_bit = utils.ip_netmask_to_int_netmask(net_mask)
                    network_id_vip_dict[net['id']] = {
                        'vip': net_vip,
                        'mask': str(net_mask_bit),
                        'is_default_stack': net['is_default_stack'],
                        'network_type': net.get('network_type'),
                        'name': net.get('name'),
                        'domain_name': getattr(vip, "domain_name", "")}
                    break
        return network_id_vip_dict

    def get_tecsclient_and_public_vips(self, cluster_id=None):
        # for tecs cluster
        vips_dict = {}
        net_list = ['PUBLICAPI', 'TECSClient']
        try:
            if not cluster_id:
                cluster_id = api_cmn.get_cluster_id(self.req_context)
            net_id_vip_dict = self.get_vips_by_network_types(
                net_list, 'reverse_proxy', cluster_id)
        except Exception as e:
            msg = 'Not find reverse_proxy, %s' % utils.exception_to_str(e)
            LOG.info(msg)
            return vips_dict
        public_vip = tecsclient_vip = ''
        extra_public_vip = ''
        extra_tecsclient_vip = extra_tecsclient_vip_mask = ''
        public_vip_domain_name = ''
        tecsclient_vip_domain_name = ''
        for vip_dict in net_id_vip_dict.values():
            if vip_dict.get('network_type') == 'PUBLICAPI':
                if vip_dict.get('is_default_stack'):
                    public_vip = vip_dict['vip']
                    public_vip_domain_name = vip_dict['domain_name']
                else:
                    extra_public_vip = vip_dict.get('vip')
            if vip_dict.get('network_type') == 'TECSClient':
                if vip_dict.get('is_default_stack'):
                    tecsclient_vip = vip_dict['vip']
                    tecsclient_vip_domain_name = vip_dict['domain_name']
                else:
                    extra_tecsclient_vip = vip_dict.get('vip')
                    extra_tecsclient_vip_mask = str(vip_dict.get('mask'))
        vips_dict['tecsclient_vip'] = tecsclient_vip
        vips_dict['public_vip'] = public_vip
        vips_dict['extra_public_vip'] = extra_public_vip
        vips_dict["extra_tecsclient_vip"] = extra_tecsclient_vip
        vips_dict["extra_tecsclient_vip_mask"] = extra_tecsclient_vip_mask
        vips_dict['tecsclient_vip_domain_name'] = tecsclient_vip_domain_name
        vips_dict['public_vip_domain_name'] = public_vip_domain_name
        LOG.info('vips_dict: %s' % vips_dict)
        return vips_dict

    def get_daisy_mgnt_vip(self, req, cluster_id=None):
        # later, cluster id must be given
        if not cluster_id:
            cluster_id = api_cmn.get_cluster_id(req.context)
        vips_dict = {}
        try:
            daisy_role = self.db_api.get_role_detail_by_name(req.context,
                                                             'daisy',
                                                             cluster_id)
        except Exception:
            LOG.info('no daisy role in cluster %s' % cluster_id)
            return vips_dict
        management_networks = self.db_api.column_networks_get(
            req.context, ['network_type', 'vlan_id', 'ip_ranges'],
            filters={'network_type': 'MANAGEMENT', 'cluster_id': cluster_id,
                     'is_default_stack': 1})
        for network_meta in management_networks:
            if network_meta.get('type') == 'template':
                continue
            network_id = network_meta.get('id')
            network_name = network_meta.get('name')
            meta = {"network_id": network_id, "role_id": daisy_role["id"]}
            daisy_mgnt_vip_info = self.get_vips(req, meta) or [{}]
            daisy_mgnt_vip = daisy_mgnt_vip_info[0].get("vip") or ''
            daisy_mgnt_vip = daisy_mgnt_vip.lower() if daisy_mgnt_vip else ""
            if not daisy_mgnt_vip:
                continue
            cidr, vlan_id = \
                api_cmn.get_cidr_vlan_by_ip_tolerant(daisy_mgnt_vip,
                                                     network_meta)
            vips_dict['daisy_mgnt_vip'] = daisy_mgnt_vip
            vips_dict['network_id'] = network_id
            vips_dict['network_name'] = network_name
            vips_dict['network_cidr'] = cidr
            vips_dict['vlan_id'] = vlan_id
        return vips_dict

    def update_daisy_mgnt_vip(self, req, daisy_vip, cluster_id=None):
        if not cluster_id:
            cluster_id = api_cmn.get_cluster_id(req.context)
        role_detail = self.db_api.get_role_detail_by_name(req.context, 'daisy')
        params = {'context': req.context,
                  'cluster_id': cluster_id,
                  'network_type': 'MANAGEMENT'}
        networks = self.db_api.get_cluster_network_by_network_type(**params)
        if not networks:
            raise Exception('get networks by role daisy failed.')
        default_network_id = ''
        for network in networks:
            if network['is_default_stack'] == 1:
                default_network_id = network['id']
                break
        vips_update_meta = {"role_id": role_detail['id'],
                            "network_id": default_network_id,
                            "vip": daisy_vip}
        self.db_api.vip_set(req.context, vips_update_meta)
        LOG.info(f"update daisy mgnt vip successfully, vips_update_meta: {vips_update_meta}")  # noqa

    def get_vips(self, req, meta):
        try:
            vips = self.db_api.vips_get(req.context, meta)
        except Exception as e:
            msg = "Failed to get vip 'meta=%s'." \
                  " error message: %s" % (meta, e)
            LOG.error(msg)
            raise Exception(msg)
        return vips

    def _get_role_info(self, req, role_id):
        role_info = self.db_api.role_get(req.context, role_id)
        if not role_info:
            raise exception.NotFound("Role not found")
        return role_info

    def _get_group_id(self, req, role_info, meta):
        cluster_id = meta.get('cluster_id')
        if role_info.get('name') == 'clove':
            group_ids = self.db_api.group_get_all(
                req.context,
                filters={'name': 'default_clove_manager',
                         'cluster_id': cluster_id}
            )
            if group_ids:
                return group_ids[0].get('id')
        else:
            group_id = self.db_api.get_group_id_by_role_id(
                req.context, meta.get('role_id'))
            if not group_id:
                all_group_infos = self.db_api.get_all_group_infos(req.context,
                                                                  cluster_id)
                default_ctrl_group = [
                    group for group in all_group_infos if
                    group['type'] == 'default'
                    and group['group_type'] == 'controller_node'][0]
                group_id = default_ctrl_group['id']
            return group_id

    def _get_hosts_info(self, req, group_id, role_info):
        group_hosts = self.db_api.get_hosts_by_group_id(req.context, group_id)
        need_columes = 'id,name,interfaces'
        if role_info.get('name') == 'clove':
            filters = {'node_type': 'CloveStorageManager'}
        else:
            filters = {'node_type': 'controller_node,caisson_node'}
        hosts_detail = self.db_api.column_hosts_get(
            req.context, need_columes, filters=filters)
        return group_hosts, hosts_detail

    def _check_network_assignment(self, hosts_detail, group_hosts, network_name):
        is_net_assigned = {}
        all_host_id_name_dict = {}
        for host_detail in hosts_detail:
            all_host_id_name_dict[host_detail['id']] = host_detail['name']
            if host_detail['id'] not in group_hosts:
                continue
            host_interfaces = host_detail.get('interfaces', [])
            for interface in host_interfaces:
                assigned_networks = interface.get('assigned_networks', [])
                for assigned_net in assigned_networks:
                    if assigned_net.get('name') == network_name:
                        is_net_assigned[host_detail['id']] = host_detail['name']
        return is_net_assigned, all_host_id_name_dict

    def check_is_net_assigned_before_set_vip(self, req, meta, networks):
        role_id = meta.get('role_id')
        network_id = meta.get('network_id')
        if not role_id or not network_id:
            msg = ('role_id and network_id must be given together, '
                   'meta %s is invalid' % meta)
            raise Exception(msg)

        network_name = ''
        for net in networks:
            if net['id'] == network_id:
                network_name = net['name']

        role_info = self._get_role_info(req, role_id)
        group_id = self._get_group_id(req, role_info, meta)
        group_hosts, hosts_detail = self._get_hosts_info(req, group_id, role_info)
        is_net_assigned, all_host_id_name_dict = self._check_network_assignment(
            hosts_detail, group_hosts, network_name)

        if len(is_net_assigned) < len(group_hosts):
            not_be_assigned_ids = set(group_hosts) - set(is_net_assigned.keys())
            not_be_assigned_names = [
                all_host_id_name_dict[id] for id in not_be_assigned_ids]
            vip = meta.get('vip') or ''
            msg = ('Network %s with float ip %s should be assigned on hosts %s'
                   % (network_name, vip, not_be_assigned_names))
            LOG.error(msg)
            raise Exception(msg)

    def add_discovered_ip_to_assigned_networks(self, host_info, cluster_networks):
        LOG.info(f"start add discovered ip to assigned networks for host "
                 f"{host_info['name']} (id: {host_info['id']})")
        self.add_ssh_host_to_cluster_and_assigned_network(
            self.req_context, cluster_networks, host_info)
        self.auto_assigned_network_for_ssh_host(
            self.req_context, cluster_networks, host_info)
        LOG.info(f"add discovered ip to assigned networks for host "
                 f"{host_info['name']} (id: {host_info['id']}) success")

    def update_host_config(self, host_info, all_networks, current_host_config):
        host_config = self.get_host_config_interfaces(host_info, all_networks)
        host_interfaces = self.get_host_interfaces_exclude_ovs_bond(host_config)
        self.del_interfaces_deployment_netplane_info(host_interfaces)

        if not current_host_config:
            LOG.info(f"add '{host_info['name']}' config to hosts_config.")
            meta = {'host_interfaces': str(host_interfaces),
                    'host_id': host_info['id']}
            LOG.info(f'Will add configuration of host {host_info["name"]}.')
            self.db_api.host_config_add(self.req_context, meta)
        else:
            LOG.info(f"update '{host_info['name']}' config to "
                     f"{host_info['id']} hosts_config.")
            meta = {'host_interfaces': str(host_interfaces),
                    'host_id': host_info['id']}
            self.db_api.host_config_update(self.req_context,
                                           host_info['id'], meta)

    def get_host_config_interfaces(self, host_detail, all_networks):
        for interface in host_detail['interfaces']:
            if (interface['type'] == 'bond'
                    and interface['mode'] in paas_cmn.LINUX_BOND_MODE.keys()):
                interface['mode'] = paas_cmn.LINUX_BOND_MODE[interface['mode']]

        min_mac = utils.get_host_min_mac(host_detail['interfaces'])
        host_config_detail = copy.deepcopy(host_detail)
        host_config = paas_cmn.get_network_plat(self.req_context,
                                                host_config_detail,
                                                all_networks,
                                                min_mac,
                                                need_routes=False)
        return paas_cmn.sort_interfaces_by_pci(all_networks, host_config)
