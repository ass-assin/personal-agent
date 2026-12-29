# coding: utf-8
# Copyright 2010 United States Government as represented by the
# Administrator of the National Aeronautics and Space Administration.
# Copyright 2010-2011 OpenStack Foundation
# Copyright 2012 Justin Santa Barbara
# Copyright 2013 IBM Corp.
# Copyright 2015 Mirantis, Inc.
# All Rights Reserved.
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

# flake8: noqa
"""Defines interface for DB access."""

import ast
import copy
import threading
import uuid
from typing import Any, Iterable

from daisy.conf import CONF
from oslo_db import exception as db_exception
from oslo_db.sqlalchemy import session
from oslo_db.sqlalchemy.session import Session
from oslo_log import log as logging
from oslo_utils import timeutils
from functools import reduce
import osprofiler.sqlalchemy
from six.moves import xrange
import six
import operator
from operator import itemgetter
# NOTE(jokke): simplified transition to py3, behaves like py2 xrange
from six.moves import range
import sqlalchemy
import sqlalchemy.orm as sa_orm
import sqlalchemy.sql as sa_sql
from sqlalchemy import and_
from sqlalchemy import inspect, text
import types
import socket
import netaddr
import copy
import json
import datetime
from daisy.common import exception
from daisy.common import utils
from daisy.db.sqlalchemy import models
from daisy import i18n
from paas_lcm.common import constant
from daisy.common.db_retry import retry


BASE = models.BASE
sa_logger = None
LOG: logging.BaseLoggerAdapter = logging.getLogger(__name__)
_ = i18n._
_LI = i18n._LI
_LW = i18n._LW


STATUSES = ['active', 'saving', 'queued', 'killed', 'pending_delete',
            'deleted', 'deactivated']

NETWORK_SUPPORT_MULTIPLE_CIDR_VLAN = ['MANAGEMENT', 'STORAGE_DATA', 'OUTBAND']

CONF.import_group("profiler", "daisy.common.wsgi")

_FACADE = None
_LOCK = threading.Lock()
_SQL_UNDELETED_FLAG = '0'
_SQL_BOOL_VALUE = {'0': '0', '1': '1'}

DAISY_API_RESTARTED = "The daisy-api process is restarted"

Enhanced_Filter_Params = (
    'os_cpus', 'dvsc_cpus', 'dvsv_cpus', 'dvsp_cpus', 'dvs_cpus',
    'vcpu_pin_set', 'dvs_high_cpuset', 'pci_high_cpuset', 'dvsblank_cpus',
    'virtio_queue_size', 'flow_mode', 'isolcpus', 'dvs_config_type',
    'dvs_config_desc', 'hugepagesize', 'hugepages', 'hugepagesz_2M'
)
undeleted_flag = False


def _create_facade_lazily():
    global _LOCK, _FACADE
    global _SQL_UNDELETED_FLAG
    if _FACADE is None:
        with _LOCK:
            if _FACADE is None:
                _FACADE = session.EngineFacade.from_config(CONF)

                if CONF.profiler.enabled and CONF.profiler.trace_sqlalchemy:
                    osprofiler.sqlalchemy.add_tracing(sqlalchemy,
                                                      _FACADE.get_engine(),
                                                      "db")
                db_engine = _FACADE.get_engine()
                if db_engine.name != 'sqlite':
                    _SQL_UNDELETED_FLAG = 'false'
                    _SQL_BOOL_VALUE['0'] = 'false'
                    _SQL_BOOL_VALUE['1'] = 'true'

    return _FACADE


def get_engine():
    facade = _create_facade_lazily()
    return facade.get_engine()


def get_session(autocommit=True, expire_on_commit=False) -> session.Session:
    facade = _create_facade_lazily()
    return facade.get_session(autocommit=autocommit,
                              expire_on_commit=expire_on_commit)


def _check_host_id(host_id):
    """
    check if the given host id is valid before executing operations. For
    now, we only check its length. The original purpose of this method is
    wrapping the different behaviors between MySql and DB2 when the host id
    length is longer than the defined length in database model.
    :param host_id: The id of the host we want to check
    :return: Raise NoFound exception if given host id is invalid
    """
    if (host_id and
            len(host_id) > models.Host.id.property.columns[0].type.length):
        raise exception.NotFound()


def _checker_the_ip_or_hostname_valid(ip_str):
    try:
        socket.gethostbyname_ex(ip_str)
        return True
    except Exception:
        if netaddr.IPAddress(ip_str).version == 6:
            return True
        else:
            return False


def ip_into_int(ipaddr):
    '''
    Input param ipaddr format: 192.168.1.201 or 2001:250:3000:1::2:3
    return decimalism integer ipaddr value
    >>> int(netaddr.ip.IPAddress('2001:250:3000:1::2:1'))
    42540535079903331694909519175818018817L
    >>> int(netaddr.ip.IPAddress('192.168.1.201'))
    3232235977
    '''
    return int(netaddr.ip.IPAddress(ipaddr))


def is_in_ip_range(ip, ip_range):
    """
    Check ip is in ip range
    :param ip: Ip will be checked, like:192.168.1.2.
    :param network: Ip range,like:
    {u'start': u'192.168.1.20', u'end': u'192.168.1.21'}.
    :return: If ip in range,return True,else return False.
    """
    cidr_and_range_flag = False
    if ip_range.get('start') and ip_range.get('end'):
        integer_start_ip = ip_into_int(ip_range['start'])
        integer_end_ip = ip_into_int(ip_range['end'])
        ip_int = ip_into_int(ip)
        if integer_start_ip <= ip_int <= integer_end_ip:
            cidr_and_range_flag = True
        else:
            return False
    elif ip_range.get('cidr', None):
        if utils.is_ip_in_cidr(ip, ip_range['cidr']):
            cidr_and_range_flag = True
        else:
            return False
    return cidr_and_range_flag


def get_used_ip_from_roles_tables(session):
    roles_info_sql = "select vip,public_vip,db_vip,glance_vip,mongodb_vip," \
                     "outband_vip,provider_public_vip,tecsclient_vip," \
                     "provider_mgnt_vip from roles where " \
                     "roles.type!='template' and roles.deleted=%s" \
                     % _SQL_UNDELETED_FLAG
    text_sql = text(roles_info_sql)
    roles_vip = session.execute(text_sql).fetchall()

    tmp_vips = [vip for role_vip in roles_vip for vip in
                role_vip if vip]
    vips = []
    for vip in tmp_vips:
        ip = str(netaddr.IPNetwork(vip))
        standard_ip = str(netaddr.IPAddress(ip.split('/')[0]))
        vips.append(standard_ip)
    LOG.info('Used ip in roles: %s ' % vips)
    return vips


def get_used_ip_from_vips_table(session):
    vips_info_sql = \
        "select vip from vips where vips.deleted=%s" % _SQL_UNDELETED_FLAG
    text_sql = text(vips_info_sql)
    vips_vip = session.execute(text_sql).fetchall()
    vips = [str(netaddr.IPAddress(vip))
            for vip_vip in vips_vip
            for vip in vip_vip if vip]
    LOG.info('Used ip in vips: %s ' % vips)
    return vips


@retry
def get_used_ip_from_ip_ranges_gateway(session=None):
    session = session or get_session()
    query = session.query(models.IpRange.gateway).filter_by(deleted=False)
    query_gateways = query.all()
    gateway_list = []
    for tmp_gateway in query_gateways:
        if (tmp_gateway and tmp_gateway[0] and
                tmp_gateway[0] not in gateway_list):
            standard_ip = str(netaddr.IPAddress(tmp_gateway[0]))
            gateway_list.append(standard_ip)

    LOG.info('Used ip in ip_ranges gateway: %s ' % gateway_list)
    return gateway_list


def get_used_ip_from_assigned_networks_table(session):
    assigned_networks_ip = []
    sql_ip = "select assigned_networks.ip from assigned_networks \
             where assigned_networks.deleted=%s" \
             % _SQL_UNDELETED_FLAG
    text_sql = text(sql_ip)
    query_ip_list = session.execute(text_sql).fetchall()
    for tmp_ip in query_ip_list:
        ip_pop = tmp_ip[0]
        if not ip_pop:
            continue
        standard_ip = str(netaddr.IPAddress(ip_pop))
        assigned_networks_ip.append(standard_ip)
    LOG.debug('Used ip in assigned_networks: %s ' % assigned_networks_ip)
    return assigned_networks_ip


def get_used_ip_from_ip_ranges_used_ips(
        exclude_paas_vm_ips, session, host_name='', check_paas_vip=True):
    querys = session.query(models.IpRange).filter_by(
        deleted=False).all()
    ip_ranges_used_ip = []
    # used_ips :  [{ip1: host_id1}, {ip2: host_id2}]
    for item in querys:
        if item['used_ips']:
            tmp_used_ips = ast.literal_eval(item['used_ips'])
            for ip_info in tmp_used_ips:
                ip_addr = list(ip_info.keys())[0]
                if exclude_paas_vm_ips and ip_info[ip_addr] in ["", "vip"]:
                    # don't add paas vm ip and vip
                    continue
                if not check_paas_vip and ip_info[ip_addr] == 'vip':
                    # don't add paas vip
                    continue
                if host_name and ip_info[ip_addr] == host_name:
                    continue
                standard_ip = str(netaddr.IPAddress(ip_addr))
                ip_ranges_used_ip.append(standard_ip)
    LOG.info("Used ip in ip_ranges table used_ip: %s"
             % ip_ranges_used_ip)
    return ip_ranges_used_ip


@retry
def get_table_used_ip(session=None, exclude_paas_vm_ips=False,
                      host_name='', check_paas_vip=True):
    session = session or get_session()
    table_used_ip = {}
    role_vips = get_used_ip_from_roles_tables(session)
    table_used_ip['role_vip'] = role_vips
    vips = get_used_ip_from_vips_table(session)
    table_used_ip['vip'] = vips
    gateway_list = get_used_ip_from_ip_ranges_gateway(session)
    table_used_ip['gateway_ip'] = gateway_list

    assigned_networks_ip = get_used_ip_from_assigned_networks_table(
        session)
    table_used_ip['assigned_networks_ip'] = assigned_networks_ip

    ip_ranges_used_ip = get_used_ip_from_ip_ranges_used_ips(
        exclude_paas_vm_ips, session, host_name=host_name,
        check_paas_vip=check_paas_vip)
    table_used_ip['ip_ranges_used_ip'] = ip_ranges_used_ip
    return table_used_ip


def get_used_ip_exclude_ssh_ip(
        session, exclude_paas_vm_ips=False, host_name=''):
    table_used_ip = get_table_used_ip(
        session, exclude_paas_vm_ips=exclude_paas_vm_ips, host_name=host_name)
    used_ip_list = []
    [used_ip_list.extend(ip_list)
     for ip_list in table_used_ip.values() if ip_list]
    standard_used_ip_list = list(set(used_ip_list))
    LOG.debug('Used ip exclude ssh ip: %s' % standard_used_ip_list)
    return standard_used_ip_list


@retry
def get_all_used_ip(session=None, exclude_ips=[],
                    exclude_paas_vm_ips=False, host_name=''):
    session = session or get_session()
    used_ip_list = copy.deepcopy(exclude_ips)
    used_ip_list_tmp = get_used_ip_exclude_ssh_ip(
        session, exclude_paas_vm_ips=exclude_paas_vm_ips, host_name=host_name)
    used_ip_list.extend(used_ip_list_tmp)
    sql_ip_tmp = "select ip from host_interface_ips where "\
                 "host_interface_ips.deleted=%s" % _SQL_UNDELETED_FLAG
    text_sql = text(sql_ip_tmp)
    query_ip_list_tmp = session.execute(text_sql).fetchall()
    ip_list = []
    for ip_list_tmp in query_ip_list_tmp:
        ip_list.append(str(netaddr.IPAddress(ip_list_tmp[0])))
    used_ip_list.extend(ip_list)
    all_used_ip_list = list(set(used_ip_list))
    return all_used_ip_list


def get_all_used_ip_with_cluster_id(cluster_id, session=None, exclude_ips=[]):
    return get_all_used_ip(session=session, exclude_ips=exclude_ips)


@retry
def get_network_assigned_ips(network_id,
                             is_cidr_changed=True,
                             session=None):
    session = session or get_session()
    query_nets_id = [network_id]
    if not is_cidr_changed:
        # same cidr networks ip should be included
        same_cidr_networks_id = \
            get_same_cidr_network_id(network_id, session=session)
        query_nets_id.extend(same_cidr_networks_id)

    query_ip_list = \
        session.query(models.AssignedNetworks.ip).filter(
            models.AssignedNetworks.network_id.in_(query_nets_id)
        ).filter_by(deleted=False).all()
    assign_ips = set([tmp_ip[0] for tmp_ip in query_ip_list
                      if tmp_ip and tmp_ip[0]])
    ip_range_used_ips = \
        get_used_ips_from_ip_ranges_table(session=session,
                                          network_id_list=query_nets_id,
                                          ignore_vip=True)
    assign_ips = assign_ips.union(ip_range_used_ips)
    return list(assign_ips)


@retry
def get_network_cidr_list(network_id):
    session = get_session()
    return _get_network_cidr_list(session, network_id)


def _get_network_cidr_list(session, network_id):
    query = session.query(models.IpRange.cidr).filter_by(
        network_id=network_id).filter_by(deleted=False).order_by(
            models.IpRange.cidr.asc())
    query_cidrs = query.all()
    cidr_list_tmp = []
    for tmp_cidr in query_cidrs:
        if tmp_cidr and tmp_cidr[0]:
            cidr_list_tmp.append(tmp_cidr[0])
    cidr_list = list(set(cidr_list_tmp))
    cidr_list.sort(key=cidr_list_tmp.index)
    filter = {'id': network_id,
              'deleted': False}
    if not cidr_list:
        query = session.query(models.Network).filter_by(**filter).one()
        if query.cidr:
            cidr_list = [query.cidr]
    return cidr_list


@retry
def get_cidr_and_vlan_with_network_name(cluster_id, network_plane_name):
    session = get_session()
    sql_network_plane_info = \
        "select networks.id,networks.vlan_id,networks.network_type \
         from networks where networks.name='%s' and networks.type!='template'\
         and networks.deleted=%s" % (network_plane_name, _SQL_UNDELETED_FLAG)
    query_network_plane_info = session.execute(
        sql_network_plane_info).fetchone()
    if not query_network_plane_info:
        sql_network_plane_info = \
            "select logic_networks.id,logic_networks.segmentation_id," \
            "logic_networks.type from logic_networks where " \
            "logic_networks.name='%s' and logic_networks.deleted=%s" \
            % (network_plane_name, _SQL_UNDELETED_FLAG)
        query_network_plane_info = \
            session.execute(sql_network_plane_info).fetchone()
    network_id = query_network_plane_info[0]
    vlan_id = str(query_network_plane_info[1] or '')
    network_type = query_network_plane_info[2]
    tmp_cidr_list = []
    cidr_list = []
    vlan_id_list = []
    filter = {'network_id': network_id}
    query_ip_ranges = _get_network_ip_ranges(filter)
    for ip_range in query_ip_ranges:
        cidr = ip_range['cidr']
        if cidr:
            tmp_cidr_list.append(cidr)
    if network_type in NETWORK_SUPPORT_MULTIPLE_CIDR_VLAN:
        for ip_range in query_ip_ranges:
            if ip_range['vlan_id']:
                vlan_id_list.append(ip_range['vlan_id'])
    if vlan_id:
        vlan_id_list.append(vlan_id)
    if tmp_cidr_list:
        cidr_list = utils.convert_cidrs_to_right_format(tmp_cidr_list)

    return list(set(vlan_id_list)), list(set(cidr_list))


def network_with_same_cidr_vlan(
        cluster_id, network_plane_name, assigned_networks, need_ip=False):
    network_plane = {}
    vlan_id, cidr = get_cidr_and_vlan_with_network_name(
        cluster_id, network_plane_name)
    for assigned_network in assigned_networks:
        tmp_network_plane_name = assigned_network['name']
        tmp_vlan_id, tmp_cidr = get_cidr_and_vlan_with_network_name(
            cluster_id, tmp_network_plane_name)
        if network_plane_name != tmp_network_plane_name:
            if set(vlan_id) == set(tmp_vlan_id) and set(cidr) == set(tmp_cidr):
                if need_ip and not assigned_network.get('ip'):
                    continue
                network_plane = assigned_network
                break
    return network_plane


# for example:
# merged_by_cidr_vlan['(10,23)'] = [management_network_plane]
# merged_by_cidr_vlan['(9,24)'] = [
# deployment_network_plane,storage_network_plane]
# merged_networks=[{'network_id': 'xx1', 'name':'MAGEMENT','ip':"10.43.177.2"},
#                  {'network_id': 'xx1,xx2',
#                   'name':'DEPLOYMENT,STORAGE_MNT','ip':""}]

@retry
def merge_networks_for_unifiers(cluster_id, assigned_networks, session=None):
    session = session or get_session()
    merged_by_cidr_vlan = {}
    merged_by_cidr_vlan = {}
    merged_networks = []
    for network_plane in assigned_networks:
        network_plane_name = network_plane['name']
        sql_network_plane_info = \
            "select networks.vlan_id, networks.id, \
             networks.network_type from networks \
             where networks.name='%s' and networks.type!='template' \
             and networks.deleted=%s" % (network_plane_name,
                                         _SQL_UNDELETED_FLAG)

        query_network_plane_info = \
            session.execute(sql_network_plane_info).fetchone()
        if not query_network_plane_info:
            sql_network_plane_info = \
                "select logic_networks.segmentation_id,logic_networks.id, \
                 logic_networks.type from logic_networks \
                 where logic_networks.name='%s' and \
                 logic_networks.deleted=%s" % (network_plane_name,
                                               _SQL_UNDELETED_FLAG)
            query_network_plane_info = \
                session.execute(sql_network_plane_info).fetchone()
        vlan_id = str(query_network_plane_info[0] or '')
        if network_plane.get('network_id'):
            network_id = network_plane['network_id']
        else:
            network_id = query_network_plane_info[1]
            network_plane['network_id'] = network_id
        network_type = query_network_plane_info[2]
        if network_type == 'DATAPLANE':
            merged_networks.append({'name': network_plane['name'],
                                    'network_id': network_plane['network_id'],
                                    'ip': network_plane.get('ip', ''),
                                    'network_type': 'DATAPLANE'})
            continue
        if not vlan_id:
            vlan_id = ''
        network_cidr = ''
        cidr_list = _get_network_cidr_list(session, network_id)
        ip = str(network_plane.get('ip', ''))
        if ip:
            for tmp_cidr in cidr_list:
                if utils.is_ip_in_cidr(ip, tmp_cidr):
                    network_cidr = tmp_cidr
                    break
            vlan_id = _get_subnet_vlan_id(session, network_id, network_type,
                                          ip, vlan_id)
        if network_cidr:
            normal_cidr = utils.cidr_convert_to_right_format(network_cidr)
            index = (vlan_id, normal_cidr)
        else:
            index = (vlan_id, cidr_list[0])
        if index in merged_by_cidr_vlan:
            merged_by_cidr_vlan[index].append(network_plane)
        else:
            merged_by_cidr_vlan[index] = [network_plane]

    for networks in merged_by_cidr_vlan.values():
        same_networks = []
        for network in networks:
            is_network_merged = False
            for merged_network in same_networks:
                if (network.get('ip', None) ==
                        merged_network.get('ip', None)):
                    is_network_merged = True
                    if (merged_network.get('network_id') and
                            network['network_id'] not in merged_network[
                                'network_id'].split(',')):
                        merged_network['network_id'] = \
                            merged_network['network_id'] +\
                            ',' + network['network_id']
                        merged_network['name'] = \
                            merged_network['name'] + ',' + network['name']
                        merged_network['network_type'] = \
                            merged_network['network_type'] +\
                            ',' + network['network_type']
            if not is_network_merged:
                same_networks.append({'name': network['name'],
                                      'network_id': network['network_id'],
                                      'ip': network.get('ip', None),
                                      'network_type': network.get(
                                          'network_type')})
        merged_networks += same_networks
    return merged_networks


def _get_subnet_vlan_id(session, network_id, network_type, ip, vlan_id):
    if network_type in NETWORK_SUPPORT_MULTIPLE_CIDR_VLAN:
        query = session.query(
            models.IpRange.cidr, models.IpRange.vlan_id).filter_by(
            network_id=network_id).filter_by(deleted=False)
        query_ip_ranges = query.all()
        for ip_range in query_ip_ranges:
            cidr = ip_range[0]
            vlan_id_tmp = ip_range[1]
            if vlan_id_tmp:
                if utils.is_ip_in_cidr(ip, cidr):
                    vlan_id = vlan_id_tmp
                    break
    return vlan_id


@retry
def check_ip_exist(cluster_id: str, network_plane_ip: str,
                   session: Session | None = None,
                   host_id: str | None = None,
                   **kwargs: Any) -> None:
    object: str | None = kwargs.get('object')
    check_paas_vip: bool = kwargs.get('check_paas_vip', True)
    if not network_plane_ip:
        LOG.info("IP is empty, no need to check")
        return
    if check_is_ip_on_replaced_host(network_plane_ip, session,
                                    host_id=host_id):
        # 计算节点替换，现在先新增新数据，再删除旧数据
        return
    session = session or get_session()
    table_used_ip = get_table_used_ip(
        session, check_paas_vip=check_paas_vip)

    ignore_ips = set()
    # ignore paas ips on this host
    if host_id:
        ignore_ips = get_used_ips_from_ip_ranges_table(session=session,
                                                       host_id=host_id)
    # allow different networks with same ip in the same interface
    for table, ip_list in table_used_ip.items():
        used_ip_list = list(set(ip_list) - ignore_ips)
        if network_plane_ip in used_ip_list:
            msg = "Error:The IP %s for %s already exist in %s."\
                % (network_plane_ip, object, table)
            LOG.error(msg)
            raise exception.Forbidden(msg)


def get_host_ssh_ips(host_interfaces):
    host_ips = []
    for interface in host_interfaces:
        if not interface.get('ip_list'):
            continue
        for ip_info in interface['ip_list']:
            host_ips.append(ip_info['ip'])
    return host_ips


def remove_pxe_ip(ip_set):
    filter_by = {'type': 'system', 'network_type': 'DEPLOYMENT'}
    context = None
    deploy_networks = get_networks_by_filter(context, filter=filter_by)
    deploy_network_cidrs = []
    for network in deploy_networks:
        if network.get('ip_ranges'):
            deploy_network_cidrs = [
                range['cidr'] for range in
                network['ip_ranges'] if range.get('cidr')]
            break
    if not deploy_network_cidrs:
        return ip_set
    ips = set()
    for ip in ip_set:
        is_network_ip = utils.is_ip_in_cidr_list(ip, deploy_network_cidrs)
        if not is_network_ip:
            ips.add(ip)
    return ips


@retry
def check_add_host_ips_conflict(host_ips, session=None,
                                host_name='', all_ips=None):
    session = session or get_session()
    if not all_ips:
        all_ips = get_all_used_ip(
            session=session, exclude_paas_vm_ips=True, host_name=host_name)
    confict_ips = set(host_ips).intersection(all_ips)
    if not confict_ips:
        return
    real_conflict_ips = remove_pxe_ip(confict_ips)
    real_conflict_ips = {ip for ip in real_conflict_ips
                         if not check_is_ip_on_replaced_host(
                             ip, session=session)}
    if not real_conflict_ips:
        return
    msg = ("IP conflict, '%s' has exist in daisy db"
           % ','.join(real_conflict_ips))
    LOG.error(msg)
    raise exception.Forbidden(msg)


@retry
def check_is_ip_on_replaced_host(network_plane_ip: str,
                                 session: Session | None = None,
                                 host_id: str | None = None) -> bool:
    context = None
    session = session or get_session()
    host_ids = get_host_ids_by_ip(context, network_plane_ip, session)
    LOG.info(f"get host ids by network_plane_ip: {network_plane_ip}, "
             f"host_ids is: {sorted(host_ids)}, current host_id is: {host_id}")
    if not host_ids:
        LOG.info('No matched host can be found for network plane ip %s'
                 % network_plane_ip)
        return False
    replaced_ids = []
    other_ids = []
    for candidate_host_id in host_ids:
        if candidate_host_id == host_id:
            continue
        host_info = column_host_get(context, candidate_host_id,
                                    'mark_replace', session)
        if host_info.get('mark_replace', 0) == 1:
            replaced_ids.append(candidate_host_id)
        else:
            other_ids.append(candidate_host_id)
    if not replaced_ids:
        LOG.info('ip %s is not used by any replacing host, keep ip check'
                 % network_plane_ip)
        return False
    if other_ids:
        LOG.info('ip %s is also used by host %s which is not in '
                 'replacing, keep ip check'
                 % (network_plane_ip, ','.join(other_ids)))
        return False
    LOG.info('ip %s is only used by replacing hosts and current host, '
             'skip ip check' % network_plane_ip)
    return True


@retry
def get_used_ips_from_ip_ranges_table(session=None,
                                      network_id_list=None,
                                      host_id=None,
                                      ignore_vip=False):
    session = session or get_session()
    used_ips = set()
    querys = session.query(models.IpRange).filter_by(
        deleted=False).all()
    for item in querys:
        if network_id_list and item['network_id'] not in network_id_list:
            continue
        if item['used_ips']:
            tmp_used_ips = ast.literal_eval(item['used_ips'])
            for ip_info in tmp_used_ips:
                if (ignore_vip and (
                        'vip' in ip_info.values() or
                        'calla_vip' in ip_info.values())):
                    continue
                if not host_id:
                    used_ips.add(list(ip_info.keys())[0])
                elif ip_info.values() and list(ip_info.values())[0] == host_id:
                    used_ips.add(list(ip_info.keys())[0])
    return used_ips


def check_ip_ranges(ip_ranges_one, used_ip_list):
    ip_ranges_end = ip_ranges_one[1]
    ip_ranges_start = ip_ranges_one[0]
    inter_num = ip_into_int(ip_ranges_start)
    ip_ranges_end_inter = ip_into_int(ip_ranges_end)
    while True:
        inter_tmp = inter_num
        ip_tmp = utils.inter_ip(inter_tmp)
        if ip_tmp not in used_ip_list:
            if inter_tmp > ip_ranges_end_inter:
                break
            else:
                return [True, ip_tmp]
        else:
            inter_num = inter_tmp + 1

    return [False, None]


def change_host_name(context, values, mangement_ip, host_ref):

    def is_host_name_exist(in_hosts, origin_name, origin_id):
        for host in in_hosts:
            if (host.get("name", "") == origin_name and host.get(
                    'mark_replace') != 1 and host.get("id", "") != origin_id):
                return True
        return False

    # The host name has been assigned and no redistribution is required.
    if values.get('name', None):
        return
    if getattr(host_ref, "name", None):
        return
    if mangement_ip and host_ref.os_status != "active":
        host_name = "host-" + mangement_ip.replace('.', '-')
        host_name = host_name.replace(":", "-")
        hosts = host_get_all(context)
        if is_host_name_exist(hosts, host_name, getattr(host_ref, "id")):
            raise exception.Duplicate("Host name %s already exists!"
                                      % host_name)
        values['name'] = host_name


def compare_same_cidr_ip(x, y):
    return eval(x[0].split('.').pop()) - eval(y[0].split('.').pop())


def sort_ip_ranges_by_cidr(ip_ranges, net_cidr=None):
    tmp_ip_ranges = copy.deepcopy(ip_ranges)
    convert_ip_ranges = []
    for ip_range in tmp_ip_ranges:
        if ip_range['start']:
            int_start_ip = ip_into_int(ip_range['start'])
        else:
            int_start_ip = 0
        cidr = ip_range['cidr']
        if cidr and cidr != 'None':
            cidr_ip = cidr.split('/')[0]
            int_cidr_ip = ip_into_int(cidr_ip)
        elif net_cidr and utils.is_ip_in_cidr(ip_range['start'], net_cidr):
            cidr_ip = net_cidr.split('/')[0]
            int_cidr_ip = ip_into_int(cidr_ip)
        else:
            int_cidr_ip = 0
        convert_ip_ranges.append((int_cidr_ip, int_start_ip, ip_range))
    convert_ip_ranges = sorted(convert_ip_ranges, key=itemgetter(0, 1))
    sorted_ip_ranges = [ip_range[2] for ip_range in convert_ip_ranges]
    return sorted_ip_ranges


def sort_ip_ranges_with_cidr(ip_ranges, net_cidr=None):
    '''
    ip_ranges=[(start,end,cidr,gateway),
            ('12.18.1.5', '12.18.1.6', '12.18.1.1/24', '12.18.1.5'),
            ('12.18.1.15', '12.18.1.16', '12.18.1.1/24', '12.18.1.5'),
            ('13.18.1.5', '13.18.1.5', '13.18.1.1/24', '13.18.1.5'),
            ('2.1.1.12', '2.1.1.12', '2.1.1.1/24', '2.1.1.1'),
            ('2.1.1.17', '2.1.1.32', '2.1.1.1/24', '2.1.1.1'),
            ('9.18.1.1', '9.18.1.2', '9.18.1.1/24', '9.18.1.1'),
            ('', '', '9.8.1.1/24', '9.8.1.1'),
            ('9.18.1.1', '9.18.1.2', '', ''),]
    '''
    tmp_ip_ranges = copy.deepcopy(ip_ranges)
    convert_ip_ranges = []
    for ip_range in tmp_ip_ranges:
        if ip_range[0]:
            int_start_ip = ip_into_int(ip_range[0])
        else:
            int_start_ip = 0
        cidr = ip_range[2]
        if cidr and cidr != 'None':
            cidr_ip = cidr.split('/')[0]
            int_cidr_ip = ip_into_int(cidr_ip)
        elif net_cidr and utils.is_ip_in_cidr(ip_range[0], net_cidr):
            cidr_ip = net_cidr.split('/')[0]
            int_cidr_ip = ip_into_int(cidr_ip)
        else:
            int_cidr_ip = 0
        convert_ip_ranges.append((int_cidr_ip, int_start_ip, ip_range))
    convert_ip_ranges = sorted(convert_ip_ranges, key=itemgetter(0, 1))
    sorted_ip_ranges = [ip_range[2] for ip_range in convert_ip_ranges]
    return sorted_ip_ranges


# get same cidr networks, used by ip assigned.
@retry
def get_same_cidr_of_networks(network_plane_names, cluster_id, session=None):
    session = session or get_session()
    same_cidr_list = []
    flag = 0
    for name in network_plane_names:
        flag = flag + 1
        sql_network_plane_info = "select networks.id from networks \
                                  where networks.name='%s' and \
                                  networks.type!='template' \
                                  and networks.deleted=%s" \
                                  % (name, _SQL_UNDELETED_FLAG)
        query_network_plane_info = \
            session.execute(sql_network_plane_info).fetchone()
        if not query_network_plane_info:
            sql_network_plane_info = \
                "select logic_networks.id from logic_networks \
                 where logic_networks.name='%s' and \
                 logic_networks.type!='template' \
                 and logic_networks.deleted=%s" % (name, _SQL_UNDELETED_FLAG)
            query_network_plane_info = \
                session.execute(sql_network_plane_info).fetchone()
        network_id = list(query_network_plane_info.values())[0]
        cidr_list = _get_network_cidr_list(session, network_id)
        right_cidr_list_format = []
        for cidr in cidr_list:
            cidr_split = cidr.split('/')
            mask = ~(2**(32 - int(cidr_split[1])) - 1)
            ip_validvalue = ip_into_int(cidr_split[0]) & mask
            ip_str = utils.inter_ip(ip_validvalue)
            cidr = ip_str + '/' + cidr_split[1]
            right_cidr_list_format.append(cidr)
        if flag == 1:
            same_cidr_list = right_cidr_list_format
        else:
            same_cidr_list = (list(set(right_cidr_list_format) &
                                   set(same_cidr_list)))
    return same_cidr_list


@retry
def get_cluster_networks_relate_network_id(network_id, session=None):
    session = session or get_session()
    all_query = session.query(models.ClusterNetwork).filter_by(deleted=False)
    network_query = all_query.filter_by(network_id=network_id)
    cluster_ids = [c_n.cluster_id for c_n in network_query.all()]
    network_ids = [c_n.network_id for c_n in all_query.all()
                   if c_n.network_id != network_id and
                   c_n.cluster_id in cluster_ids]
    return set(network_ids)


# get same cidr networks from relate cluster networks,
# used by network meta updated.
@retry
def get_same_cidr_network_id(network_id, session=None):
    session = session or get_session()
    network_ids = get_cluster_networks_relate_network_id(
        network_id, session=session)
    same_cidr_networks_id = []
    net_cidrs = get_network_cidr_list(network_id)
    all_networks = \
        session.query(models.Network).filter_by(deleted=False).all()
    for tmp_net in all_networks:
        tmp_net_id = tmp_net.id
        if tmp_net_id not in network_ids:
            continue
        tmp_net_type = tmp_net.network_type
        if (tmp_net.type == 'template' or
                tmp_net_id == network_id or
                tmp_net_type == 'DATAPLANE'):
            continue
        tmp_net_cidrs = _get_network_cidr_list(session, tmp_net_id)
        if set(net_cidrs) == set(tmp_net_cidrs):
            same_cidr_networks_id.append(tmp_net_id)
    if same_cidr_networks_id:
        LOG.info("Network %s same cidr with %s"
                 % (network_id, same_cidr_networks_id))
    return same_cidr_networks_id


def get_all_ip_rangs(cidr, network_id, session):
    filter = {'network_id': network_id, 'cidr': cidr}
    query_ip_ranges = _get_network_ip_ranges(filter)
    all_full_ip_ranges = []
    if len(query_ip_ranges) == 1:
        tmp_cidr_ranges = utils.cidr_convert_to_ip_ranges(cidr)
        query_ip_ranges = query_ip_ranges[0]
        start_ip = query_ip_ranges.start or tmp_cidr_ranges[0]
        end_ip = query_ip_ranges.end or tmp_cidr_ranges[1]
        tmp_full_ip_ranges = [start_ip, end_ip, cidr, '']
        all_full_ip_ranges.append(tmp_full_ip_ranges)
    else:
        for ip_range in query_ip_ranges:
            tmp_full_ip_ranges = \
                [ip_range.start, ip_range.end, cidr, ip_range.gateway]
            all_full_ip_ranges.append(tmp_full_ip_ranges)
    sort_query_ip_ranges = sort_ip_ranges_with_cidr(all_full_ip_ranges)
    LOG.info('sort_query_ip_ranges: %s ' % sort_query_ip_ranges)
    return sort_query_ip_ranges


def get_cidr_gateway_by_network_id(network_id, session):
    filter = {'network_id': network_id}
    ip_ranges = _get_network_ip_ranges(filter)
    cidr_gw_dict = {ip_range['cidr']: ip_range['gateway']
                    for ip_range in ip_ranges}
    return cidr_gw_dict


@retry
def get_network_info(cluster_id, network_plane_name, session=None):
    session = session or get_session()
    sql_network_plane = \
        "select id,network_type,segmentation_type from networks \
        where networks.name='%s' and networks.type!='template' \
        and networks.deleted=%s" % (network_plane_name, _SQL_UNDELETED_FLAG)
    query_network_plane = \
        session.execute(sql_network_plane).fetchone()
    if not query_network_plane:
        sql_network_plane = \
            "select id,type,segmentation_type from logic_networks \
            where logic_networks.name='%s' and logic_networks.deleted=%s" \
            % (network_plane_name, _SQL_UNDELETED_FLAG)
        query_network_plane = \
            session.execute(sql_network_plane).fetchone()
    network_info = []
    if query_network_plane:
        network_info = list(query_network_plane)
    return network_info


@retry
def get_networks_by_type(context, session=None):
    session = session or get_session()
    sql_all_network_plane_info = "select * from networks \
                                 where networks.deleted=%s \
                                 and networks.type!='template' \
                                 and networks.type!='system'" \
                                 % _SQL_UNDELETED_FLAG
    query_all_network_plane_info = \
        session.execute(sql_all_network_plane_info).fetchall()
    return query_all_network_plane_info


def get_network_gw_by_ip(ip, cidr_gw_dict):
    for cidr in cidr_gw_dict:
        if utils.is_ip_in_cidr(ip, cidr):
            return cidr_gw_dict[cidr] or ''
    LOG.info("Can't find gateway for ip %s in %s"
             % (ip, cidr_gw_dict))
    # for web display, don't need to raise
    return ''


@retry
def get_hosts_col_by_network_id(context, network_id, host_columns):
    session = get_session()
    hosts_filter = [
        models.HostInterface.deleted == undeleted_flag,
        models.AssignedNetworks.deleted == undeleted_flag,
        models.HostInterface.id == models.AssignedNetworks.interface_id,
        models.AssignedNetworks.network_id == network_id]
    host_id_gw_dict = {}
    hosts_id = None
    if 'gateway' in host_columns:
        host_columns.remove('gateway')
        hosts_id_ip = session.query(models.HostInterface.host_id,
                                    models.AssignedNetworks.ip).\
            filter(sa_sql.and_(*hosts_filter)).all()
        host_id_ip_dict = dict(hosts_id_ip)
        hosts_id = host_id_ip_dict.keys()
        cidr_gw_dict = get_cidr_gateway_by_network_id(network_id, session)
        for id in host_id_ip_dict:
            gw = get_network_gw_by_ip(host_id_ip_dict[id], cidr_gw_dict)
            host_id_gw_dict[id] = gw
    else:
        hosts_id_meta = session.query(models.HostInterface.host_id).\
            filter(sa_sql.and_(*hosts_filter)).all()
        hosts_id = [host[0] for host in hosts_id_meta]

    hosts_meta = []
    if hosts_id:
        host_columns_str = ','.join(host_columns)
        hosts_meta = column_hosts_get(context, host_columns_str,
                                      hosts_id=hosts_id)
        if host_id_gw_dict:
            [host.update({'gateway': host_id_gw_dict.get(host['id']) or ''})
                for host in hosts_meta]
    return hosts_meta


@retry
def get_cluster_network_by_network_type(context,
                                        cluster_id,
                                        network_type,
                                        with_ip_ranges=True):
    session = get_session()
    filter = {'network_type': network_type,
              'deleted': False}
    query_nets = session.query(models.Network).filter_by(**filter).all()
    cluster_nets = get_cluster_network(context, cluster_id, session)
    networks = []
    for network in query_nets:
        network_dict = network.to_dict()
        if network_dict['id'] not in cluster_nets:
            continue
        if with_ip_ranges:
            ip_ranges = get_network_ip_ranges(context, network_dict['id'])
            ip_range_list = config_ip_ranges(ip_ranges)
            network_dict['ip_ranges'] = ip_range_list
        networks.append(network_dict)
    return networks


def get_cidr_by_ref_ip(cidr_list, ref_ip):
    # ref_cidr = []
    # other_cidr = []
    for cidr in cidr_list:
        if utils.is_ip_in_cidr(ref_ip, cidr):
            return [cidr]
    msg = "No cidr found by appointing ip %s from cidr list %s" % (
        ref_ip, cidr_list)
    LOG.error(msg)
    raise exception.NotFound(msg)


def convert_ip_ranges_to_tuple_list(ip_ranges):
    tmp_ip_ranges = []
    for ip_range in ip_ranges:
        cidr = ip_range.get('cidr')
        gateway = ip_range.get('gateway') or ''
        if not ip_range.get('start') or not ip_range.get('end'):
            ip_version = utils.get_ip_version(cidr)
            start_ip_int = netaddr.IPNetwork(cidr).first
            end_ip_int = netaddr.IPNetwork(cidr).last
            # ipv6 ip range is different with ipv4
            if ip_version == "IPv4":
                # exclude network and broadcast ipaddress
                start_ip_int = start_ip_int + 1
                end_ip_int = end_ip_int - 1
            start_ip = str(netaddr.ip.IPAddress(start_ip_int))
            end_ip = str(netaddr.ip.IPAddress(end_ip_int))
        else:
            start_ip = ip_range.get('start')
            end_ip = ip_range.get('end')
        tmp_ip_ranges.append((start_ip, end_ip, cidr, gateway))
    return tmp_ip_ranges


# the funciton used in factory reconfig now
@retry
def distribute_ips_by_cidrs(cluster_id, ip_ranges, ip_num,
                            used_ips=[], exclude_ips=[], paas_vips=[]):
    LOG.info(f"paas_vips: {paas_vips}")
    if not ip_ranges:
        msg = "Error: Ip ranges is empty, can't assign ip."
        LOG.error(msg)
        raise exception.Forbidden(msg)
    session = get_session()
    distribution_ips = []
    if not used_ips:
        used_ips = get_all_used_ip(session)
    used_ip_list = list(set(used_ips + exclude_ips))
    if paas_vips:
        used_ip_list = list(set(used_ip_list) - set(paas_vips))
    LOG.info(f"used_ip_list: {used_ip_list}")
    tmp_ip_ranges = convert_ip_ranges_to_tuple_list(ip_ranges)
    sorted_ip_ranges = sort_ip_ranges_with_cidr(tmp_ip_ranges)
    remain_ips_num = ip_num
    for ip_ranges_one in sorted_ip_ranges:
        for index in xrange(remain_ips_num):
            check_ip_exist_list = check_ip_ranges(ip_ranges_one, used_ip_list)
            if check_ip_exist_list[0]:
                distribution_ip = check_ip_exist_list[1]
                if distribution_ip in distribution_ips:
                    msg = "Error: Assigned ip %s is in used ips %s." \
                        % (distribution_ip, used_ip_list)
                    LOG.error(msg)
                    raise exception.Forbidden(msg)
                distribution_ips.append(distribution_ip)
                used_ip_list.append(distribution_ip)
                if len(distribution_ips) == ip_num:
                    return distribution_ips
            else:
                # Assign ip from next ip_range
                remain_ips_num = ip_num - len(distribution_ips)
                break
    msg = "Error: Assigned %s ip from %s are insufficient except used." \
        % (str(ip_num), ip_ranges)
    LOG.error(msg)
    LOG.info("%s ip is distrbuted %s" %
             (len(distribution_ips), distribution_ips))
    raise exception.Forbidden(msg)


# ref_ip used for selecting the only cidr to distribe ip
# distribution_ip by network name. may be muti stack netplane.
@retry
def according_to_cidr_distribution_ip_new(cluster_id, network_plane_name,
                                          session=None, exclude_ips=[],
                                          ip_list=[], same_cidr_list=[],
                                          ref_ip=None, num=None):
    session = session or get_session()
    # network_infos = get_network_info(cluster_id, network_plane_name, session)
    context = None
    network_infos = _column_networks_get(
        context, ['id', 'name', 'segmentation_type', 'network_type'],
        filters={'cluster_id': cluster_id, 'name': network_plane_name})
    total_ips = []
    for network_info in network_infos:
        network_id = network_info['id']
        network_type = network_info['network_type']
        segmentation_type = network_info['segmentation_type']
        ips = _according_to_cidr_distribution_ip_for_one_net(
            network_plane_name, network_id, network_type,
            segmentation_type, session, exclude_ips=exclude_ips,
            ip_list=ip_list, same_cidr_list=same_cidr_list,
            ref_ip=ref_ip, num=num
        )
        total_ips.extend(ips)
    return total_ips


@retry
def according_to_cidr_distribution_ips_by_net_id(
        network_id, session=None, exclude_ips=None,
        ip_list=None, same_cidr_list=None,
        ref_ip=None, num=None):
    session = session or get_session()
    context = None
    network_info = _column_networks_get(
        context, ['id', 'name', 'segmentation_type', 'network_type'],
        filters={'id': network_id})[0]
    network_name = network_info['name']
    network_id = network_info['id']
    network_type = network_info['network_type']
    segmentation_type = network_info['segmentation_type']
    ips = _according_to_cidr_distribution_ip_for_one_net(
        network_name, network_id, network_type,
        segmentation_type, session, exclude_ips=exclude_ips,
        ip_list=ip_list, same_cidr_list=same_cidr_list,
        ref_ip=ref_ip, num=num)
    return ips


def _according_to_cidr_distribution_ip_for_one_net(
        network_plane_name, network_id, network_type,
        segmentation_type, session, exclude_ips=None,
        ip_list=None, same_cidr_list=None, ref_ip=None, num=None):
    if not same_cidr_list:
        cidr_list = _get_network_cidr_list(session, network_id)
    else:
        cidr_list = same_cidr_list
    if (not cidr_list or (network_type == 'DATAPLANE' and
                          segmentation_type == 'vlan')):
        return []

    if ip_list:
        for ip_config in ip_list:
            for cidr in cidr_list:
                if utils.is_ip_in_cidr(ip_config['ip'], cidr) and \
                        network_type != 'DATAPLANE':
                    return ip_config['ip']
    exclude_ips = exclude_ips or []
    used_ip_list = get_all_used_ip(session, exclude_ips)
    if ref_ip:
        LOG.info("Appoint a reference ip %s when request auto assgin ip..."
                 % ref_ip)
        cidr_list_to_assign_ip = get_cidr_by_ref_ip(cidr_list, ref_ip)
        cidr_list_new = \
            [cidr for cidr in cidr_list if cidr not in cidr_list_to_assign_ip]
        cidr_list_to_assign_ip.extend(cidr_list_new)
    else:
        cidr_list_to_assign_ip = cidr_list

    assigned_ips = []
    if not num:
        num = 1
    cur_need_num = num
    for cidr in cidr_list_to_assign_ip:
        all_ip_ranges = get_all_ip_rangs(cidr, network_id, session)
        for ip_ranges_one in all_ip_ranges:
            check_ip_exist_list = check_ip_ranges_new(
                ip_ranges_one, used_ip_list, cur_need_num)

            if check_ip_exist_list[0]:
                assigned_ips.extend(check_ip_exist_list[1])
                cur_need_num = num - len(assigned_ips)
                if len(assigned_ips) == num:
                    return assigned_ips
    if assigned_ips:
        msg = "Error:The IP address assigned by " \
              "ip ranges of %s is already insufficient." \
              "only has ip_list %s." % (network_plane_name, assigned_ips)
        LOG.error(msg)
        raise exception.Forbidden(msg)
    else:
        msg = "Error:The IP address assigned by " \
              "ip ranges of %s is already insufficient." % network_plane_name
        LOG.error(msg)
        raise exception.Forbidden(msg)


# return [False/True, ip_list]
def check_ip_ranges_new(ip_ranges_one, used_ip_list, num):
    ip_ranges_end = ip_ranges_one[1]
    ip_ranges_start = ip_ranges_one[0]
    inter_num = ip_into_int(ip_ranges_start)
    ip_ranges_end_inter = ip_into_int(ip_ranges_end)
    assigned_ip_list = []
    used_ips = set(used_ip_list)
    while True:
        inter_tmp = inter_num
        ip_tmp = utils.inter_ip(inter_tmp)
        if ip_tmp not in used_ips:
            if inter_tmp > ip_ranges_end_inter:
                break
            else:
                # return [True, ip_tmp]
                assigned_ip_list.append(ip_tmp)
                if len(assigned_ip_list) == num:
                    return [True, assigned_ip_list]

        inter_num = inter_tmp + 1
    if assigned_ip_list:
        return [True, assigned_ip_list]
    return [False, None]


# ref_ip used for selecting the only cidr to distribe ip
@retry
def according_to_cidr_distribution_ip(cluster_id, network_plane_name,
                                      session=None, exclude_ips=[],
                                      ip_list=[], same_cidr_list=[],
                                      ref_ip=None, ref_cidr=None):
    session = session or get_session()
    network_info = get_network_info(cluster_id, network_plane_name, session)
    network_id = network_info[0]
    return according_to_cidr_distribution_ip_by_net_id(
        cluster_id, network_id, session=session,
        exclude_ips=exclude_ips, ip_list=ip_list,
        same_cidr_list=same_cidr_list,
        ref_ip=ref_ip, ref_cidr=ref_cidr)


# ref_ip used for selecting the only cidr to distribe ip
@retry
def according_to_cidr_distribution_ip_by_net_id(cluster_id, network_id,
                                                session=None, exclude_ips=[],
                                                ip_list=[], same_cidr_list=[],
                                                ref_ip=None, ref_cidr=None):
    session = session or get_session()
    distribution_ip = ""
    network_info = simple_network_get(network_id, session=session)
    network_name = network_info['name']
    network_type = network_info['network_type']
    segmentation_type = network_info['segmentation_type']
    if not same_cidr_list:
        cidr_list = _get_network_cidr_list(session, network_id)
    else:
        cidr_list = same_cidr_list
    if (not cidr_list or (network_type == 'DATAPLANE' and
                          segmentation_type == 'vlan')):
        return distribution_ip

    if ip_list:
        for ip_config in ip_list:
            for cidr in cidr_list:
                if utils.is_ip_in_cidr(ip_config['ip'], cidr) and \
                        network_type != 'DATAPLANE':
                    return ip_config['ip']

    used_ip_list = get_all_used_ip(session, exclude_ips)
    if ref_cidr:
        cidr_list_to_asssign_ip = [ref_cidr]
    elif ref_ip:
        LOG.info("Appoint a reference ip %s when request auto assgin ip..."
                 % ref_ip)
        cidr_list_to_asssign_ip = get_cidr_by_ref_ip(cidr_list, ref_ip)
    else:
        cidr_list_to_asssign_ip = cidr_list
    for cidr in cidr_list_to_asssign_ip:
        all_ip_ranges = get_all_ip_rangs(cidr, network_id, session)
        for ip_ranges_one in all_ip_ranges:
            check_ip_exist_list = check_ip_ranges(ip_ranges_one, used_ip_list)
            if check_ip_exist_list[0]:
                distribution_ip = check_ip_exist_list[1]
                LOG.info("Distribute ip %s for network %s"
                         % (distribution_ip, network_id))
                return distribution_ip
    msg = "Error:The IP address assigned by " \
          "ip ranges of %s is already insufficient." % network_name
    LOG.error(msg)
    raise exception.Forbidden(msg)


@retry
def add_assigned_networks_data(context, interface, cluster_id,
                               host_interface_ref, network_plane_ids,
                               is_dataplane, network_plane_ip, session=None):
    session = session or get_session()
    update_hwinfo_change(context)
    _add_assigned_networks_data(context, interface, cluster_id,
                                host_interface_ref, network_plane_ids,
                                is_dataplane, network_plane_ip, session)


def _add_assigned_networks_data(
        context, interface, cluster_id, host_interface_ref,
        network_plane_ids, is_dataplane,
        network_plane_ip, session):
    for network_id in network_plane_ids:
        assigned_network = dict()
        assigned_network['ip'] = network_plane_ip.lower()
        assigned_networks_ref = models.AssignedNetworks()
        assigned_network['network_id'] = network_id
        if host_interface_ref.type == 'bond':
            assigned_network['mac'] = ''
        else:
            assigned_network['mac'] = interface['mac']
        assigned_network['interface_id'] = host_interface_ref.id
        if is_dataplane:
            vswitch_type = ''
            for assigned_net in interface.get('assigned_networks', []):
                if 'network_id' in assigned_net:
                    asgn_net_id = assigned_net['network_id']
                else:
                    network_info = get_network_info(
                        cluster_id, assigned_net['name'], session)
                    asgn_net_id = network_info[0]
                if asgn_net_id == network_id:
                    vswitch_type = assigned_net.get('vswitch_type', '')
                    assigned_network['dvs_nic_form'] = (
                        assigned_net.get('dvs_nic_form') or '')
                    assigned_network['enable_hw_offload'] = \
                        assigned_net.get('enable_hw_offload', False)
            vswitch_type = vswitch_type or interface.get('vswitch_type')
            if not vswitch_type:
                msg = "vswitch_type should be given when "\
                    "network type is DATAPLANE"
                raise exception.Invalid(msg)
            assigned_network['vswitch_type'] = vswitch_type
        assigned_networks_ref.update(assigned_network)
        _update_values(assigned_networks_ref, assigned_network)
        assigned_networks_ref.save(session=session)


@retry
def assign_float_ip(context, cluster_id, role_id, network_name, session):
    assigned_ips = []
    vip = {}
    query = session.query(models.Role).filter_by(id=role_id).\
        filter_by(deleted=False)
    query_role = query.one()
    if query_role.name == 'reverse_proxy':
        if not query_role.vip:
            vip['vip'] = according_to_cidr_distribution_ip(
                cluster_id, network_name, session, assigned_ips)
            assigned_ips.append(vip['vip'])

            sql_cluster_info = "select clusters.public_vip from clusters \
                                where id='%s' and clusters.deleted=%s" % (
                cluster_id, _SQL_UNDELETED_FLAG)
            query_cluster_info = session.execute(sql_cluster_info).fetchone()
            cluster_public_vip = query_cluster_info.values().pop()
            if not cluster_public_vip:
                cluster_values = dict()
                cluster_ref = _cluster_get(context, cluster_id,
                                           session=session)
                cluster_values['public_vip'] = vip['vip']
                cluster_ref.update(cluster_values)
                _update_values(cluster_ref, cluster_values)
                cluster_ref.save(session=session)
        if not query_role.glance_vip:
            vip['glance_vip'] = according_to_cidr_distribution_ip(
                cluster_id, network_name, session, assigned_ips)
            assigned_ips.append(vip['glance_vip'])

        if not query_role.db_vip:
            vip['db_vip'] = according_to_cidr_distribution_ip(
                cluster_id, network_name, session, assigned_ips)
            assigned_ips.append(vip['db_vip'])
    elif query_role.name == 'CONTROLLER_LB':
        if not query_role.vip:
            vip['vip'] = according_to_cidr_distribution_ip(
                cluster_id, network_name, session)
    if vip:
        query.update(vip, synchronize_session='fetch')


def _modify_os_version(os_version, host_ref):
    if utils.is_uuid_like(os_version):
        host_ref.os_version_id = os_version
        host_ref.os_version_file = None
    else:
        host_ref.os_version_file = os_version
        host_ref.os_version_id = None
    return host_ref


def del_network_target_for_host(context, session,
                                host_id, mgnt_networks_name,
                                dataplane_networks_name):
    if not mgnt_networks_name:
        target_status_item_delete(context, host_id,
                                  'config_apply_network',
                                  session=session)
        target_status_item_delete(context, host_id,
                                  'add_or_del_subnet_cidr',
                                  session=session)
    if not dataplane_networks_name:
        target_status_item_delete(context, host_id,
                                  'config_dataplane_route',
                                  session=session)


def dataplane_no_ip(vswitch_type, host_network_scenarios):
    if vswitch_type in ('sriov', 'pf-passthrough'):
        return True
    if host_network_scenarios == 'sdn-hierarchical':
        return True
    return False


@retry
def get_cluster_network_scenarios_by_host(host_id, session=None):
    session = session or get_session()
    cluster_filter = [
        models.Cluster.deleted == undeleted_flag,
        models.ClusterHost.deleted == undeleted_flag,
        models.ClusterHost.cluster_id == models.Cluster.id]
    clusters = session.query(models.Cluster).filter(
        sa_sql.and_(*cluster_filter)).all()
    cluster_network_scenarios = ''
    for cluster in clusters:
        if cluster['type'] == 'TECS':
            cluster_network_scenarios = cluster['network_scenarios'] or ''
            break
    return cluster_network_scenarios


def is_valid_uuid(val):
    try:
        uuid.UUID(str(val))
        return True
    except ValueError:
        return False


def _host_network_update(
        context, host_id, values, session, host_ref,
        cluster_network_scenarios):
    if not values.get('cluster'):
        values['cluster'] = get_tecs_cluster_id(session)
    host_interfaces = \
        get_host_interface(context, host_id, None, session)
    LOG.info(f"_host_network_update: host_interfaces is: {host_interfaces}")
    if host_interfaces:
        for host_interface_info in host_interfaces:
            LOG.info(f"_host_network_update: host_interface id is: {host_interface_info.id}")
            _delete_assigned_networks(
                context, host_interface_info.id, session)
        _delete_host_interface(context, host_id, session)
    if isinstance(values['interfaces'], list):
        orig_keys = values['interfaces']
    else:
        orig_keys = list(eval(values['interfaces']))
    mgnt_networks_name = []
    dataplane_networks_name = []
    for network in orig_keys:
        host_interfaces_values = network.copy()
        if len(network.get('name', '')) > 15:
            msg = 'the length of interface name:%s \
                    is larger than 15.' % network['name']
            LOG.error(msg)
            raise exception.Forbidden(msg)

        if 'assigned_networks' in host_interfaces_values:
            del host_interfaces_values['assigned_networks']
        if 'is_deployment' in host_interfaces_values:
            is_deployment = host_interfaces_values[
                'is_deployment']
            # normally is_deployment=1, and is_deployment is True
            if is_deployment in ("True", "true") or is_deployment:
                host_interfaces_values['is_deployment'] = True
            else:
                host_interfaces_values['is_deployment'] = False
        if 'id' in host_interfaces_values:
            del host_interfaces_values['id']
        if host_interfaces_values.get('vf'):
            host_interfaces_values['is_support_vf'] = True
        host_interface_ref = models.HostInterface()
        host_interface_ref.update(host_interfaces_values)
        host_interface_ref.host_id = host_id
        _update_values(host_interface_ref, host_interfaces_values)
        host_interface_ref.save(session=session)
        if host_interfaces_values.get('vf'):
            _update_host_interface_vf_info(context,
                                           host_id,
                                           host_interface_ref.id,
                                           host_interfaces_values.get('vf'),
                                           session)
        _update_host_interface_ips_info(
            context, host_interface_ref.id,
            host_interfaces_values.get('ip_list', []),
            session)

        _handle_assign_networks_ip(context, session, host_id,
                                   host_ref, values,
                                   cluster_network_scenarios,
                                   dataplane_networks_name,
                                   host_interface_ref,
                                   mgnt_networks_name, network)
    del_network_target_for_host(
        context, session, host_id, mgnt_networks_name,
        dataplane_networks_name)


@retry
def update_host_interfaces(context, host_id, values):
    values = values.copy()
    _filter_out_enhanced_params(values)
    session = get_session()
    with session.begin():
        try:
            host_ref = session.query(models.Host).filter_by(deleted=False).\
                filter_by(id=host_id).one()
        except sa_orm.exc.NoResultFound:
            msg = "No host found with ID %s" % host_id
            LOG.debug(msg)
            raise exception.NotFound(msg)

        host_interfaces_tmp = values.get('interfaces') or []
        if isinstance(host_interfaces_tmp, list):
            host_interfaces = host_interfaces_tmp
        else:
            host_interfaces = ast.literal_eval(host_interfaces_tmp)
        if host_interfaces:
            if not values.get('cluster'):
                values['cluster'] = get_tecs_cluster_id(session)
            _update_host_interfaces_for_add_host(context, session, None,
                                                 host_ref, values,
                                                 host_interfaces)
    return host_get(context, host_id)


@retry
def add_host(context, values):
    values = values.copy()
    _filter_out_enhanced_params(values)
    session = get_session()
    with session.begin():
        host_ref = models.Host()
        host_ref.update(values)
        _update_values(host_ref, values)
        try:
            host_ref.save(session=session)
        except db_exception.DBDuplicateEntry:
            raise exception.Duplicate("Node ID %s already exists!"
                                      % values['id'])

        host_interfaces_tmp = values.get('interfaces') or []
        if isinstance(host_interfaces_tmp, list):
            host_interfaces = host_interfaces_tmp
        else:
            host_interfaces = ast.literal_eval(host_interfaces_tmp)
        if host_interfaces:
            if not values.get('cluster'):
                values['cluster'] = get_tecs_cluster_id(session)
            _update_host_interfaces_for_add_host(context, session, None,
                                                 host_ref, values,
                                                 host_interfaces)

        query = session.query(models.Host).filter_by(id=host_ref.id)
        if 'cluster' in values:
            del values['cluster']
        if 'interfaces' in values:
            del values['interfaces']
        query.update(values, synchronize_session='fetch')
    return host_get(context, host_ref.id)


@retry
@utils.no_4byte_params
def _host_update(context, values, host_id):
    """
    Used internally by host_add and host_update

    :param context: Request context
    :param values: A dict of attributes to set
    :param host_id: If None, create the host, otherwise, find and update it
    """
    # NOTE(jbresnah) values is altered in this so a copy is needed
    values = copy.deepcopy(values)
    _filter_out_enhanced_params(values)
    host_cluster_values = dict()
    if host_id and 'interfaces' in values:
        update_hwinfo_change(context)
    session = get_session()
    with session.begin():
        if host_id:
            if not is_valid_uuid(host_id):
                msg = "host id %s is error" % host_id
                LOG.error(msg)
                raise exception.Forbidden(msg)
            host_ref = _host_get(context, host_id, session=session)
        else:
            host_ref = models.Host()
        cluster_host_ref = models.ClusterHost()
        if host_id:
            # Don't drop created_at if we're passing it in...
            _drop_protected_attrs(models.Host, values)
            if 'tasks' in values:
                values.pop('tasks')
            # NOTE(iccha-sethi): updated_at must be explicitly set in case
            #                   only ImageProperty table was modifited
            values['updated_at'] = timeutils.utcnow()
            host_cluster_values['updated_at'] = timeutils.utcnow()

        if host_id:
            if "os_version" in values:
                host_ref = _modify_os_version(values["os_version"], host_ref)
            if 'cluster' in values:
                host_cluster = session.query(models.ClusterHost).filter_by(
                    host_id=host_id).filter_by(cluster_id=values['cluster']).\
                    filter_by(deleted=False).all()
                if not host_cluster:
                    host_cluster_values['host_id'] = host_id
                    host_cluster_values['cluster_id'] = values['cluster']
                    if host_ref.status == 'init':
                        values['status'] = "in-cluster"
                    cluster_host_ref.update(host_cluster_values)
                    _update_values(cluster_host_ref, host_cluster_values)
                    cluster_host_ref.save(session=session)

            cluster_network_scenarios = \
                get_cluster_network_scenarios_by_host(host_id,
                                                      session=session)
            if 'role' in values:
                values.pop('role')
            if 'interfaces' in values:
                _host_network_update(
                    context, host_id, values, session, host_ref,
                    cluster_network_scenarios)
            query = session.query(models.Host).filter_by(id=host_id)
            keys = values.keys()
            refer_keys = copy.copy(list(keys))
            for k in refer_keys:
                if k not in host_ref.to_dict():
                    del values[k]
            updated = query.update(values, synchronize_session='fetch')

            if not updated:
                msg = ('update host_id %(host_id)s failed' %
                       {'host_id': host_id})
                raise exception.Conflict(msg)
            host_ref = _host_get(context, host_id, session=session)
        else:
            host_interfaces_tmp = values.get('interfaces') or []
            if isinstance(host_interfaces_tmp, list):
                host_interfaces = host_interfaces_tmp
            else:
                host_interfaces = ast.literal_eval(host_interfaces_tmp)

            node_type_tmp = values.get('node_type') or []
            if not isinstance(node_type_tmp, list):
                values['node_type'] = ast.literal_eval(node_type_tmp)

            if values.get('discover_mode') == 'SSH':
                host_ips = get_host_ssh_ips(host_interfaces)
                if host_ips:
                    LOG.info("Check ip conflict for host %s..."
                             % values.get('name'))
                    check_add_host_ips_conflict(
                        host_ips, host_name=values['name'])
            if 'cluster' in values:
                values['status'] = "in-cluster"
            if 'role' in values:
                values['status'] = "with-role"
            host_ref.update(values)
            _update_values(host_ref, values)
            try:
                host_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("Node ID %s already exists!"
                                          % values['id'])

            if "cluster" in values:
                host_cluster_values['host_id'] = host_ref.id
                host_cluster_values['cluster_id'] = values['cluster']
                cluster_host_ref.update(host_cluster_values)
                _update_values(cluster_host_ref, host_cluster_values)
                cluster_host_ref.save(session=session)

            if 'role' in values:
                values.pop('role')
            if "os_version" in values:
                host_ref = _modify_os_version(values["os_version"], host_ref)

            if host_interfaces:
                if not values.get('cluster'):
                    values['cluster'] = get_tecs_cluster_id(session)
                _update_host_interfaces_for_add_host(context, session, host_id,
                                                     host_ref, values,
                                                     host_interfaces)

            query = session.query(models.Host).filter_by(id=host_ref.id)
            if 'cluster' in values:
                del values['cluster']
            if 'interfaces' in values:
                del values['interfaces']
            if 'role' in values:
                del values['role']
            if 'os_version' in values:
                del values['os_version']
            updated = query.update(values, synchronize_session='fetch')
    return host_get(context, host_ref.id)


def _handle_assign_networks_ip(context, session, host_id, host_ref, values,
                               cluster_network_scenarios,
                               dataplane_networks_name,
                               host_interface_ref, mgnt_networks_name,
                               network):
    if network.get('assigned_networks', []):
        ip_list = network.get('ip_list', [])
        merged_assigned_networks = \
            merge_networks_for_unifiers(
                values['cluster'],
                network['assigned_networks'],
                session)
        merged_assigned_network_copy = copy.deepcopy(merged_assigned_networks)
        for merged_assigned_network in merged_assigned_network_copy:
            if not merged_assigned_network['ip']:
                merged_assigned_networks.remove(merged_assigned_network)
                merged_assigned_networks.append(merged_assigned_network)
            if merged_assigned_network.get('network_type') == \
                    'DATAPLANE':
                dataplane_networks_name.append(
                    merged_assigned_network['name'])
            else:
                mgnt_networks_name.append(
                    merged_assigned_network['name'])
        host_network_scenarios = ''
        if cluster_network_scenarios == 'sdn':
            if 'host_network_scenarios' in values:
                host_network_scenarios = \
                    values.get('host_network_scenarios')
            else:
                host_network_scenarios = \
                    host_ref.host_network_scenarios
        else:
            values['host_network_scenarios'] = ''
        _assign_networks_ip(context, session, host_id, values,
                            host_ref, host_interface_ref,
                            host_network_scenarios, ip_list,
                            merged_assigned_networks, network)


def _update_host_interfaces_for_add_host(context, session, host_id, host_ref,
                                         values, orig_keys):
    for network in orig_keys:
        host_interface_ref = models.HostInterface()
        host_interfaces_values = network.copy()

        if 'is_deployment' in host_interfaces_values:
            if host_interfaces_values['is_deployment'] in ["True", True,
                                                           "true"]:
                host_interfaces_values['is_deployment'] = True
            else:
                host_interfaces_values['is_deployment'] = False
        if host_interfaces_values.get('vf'):
            host_interfaces_values['is_support_vf'] = True
        host_interfaces_values['host_id'] = host_ref.id
        host_interface_ref.update(host_interfaces_values)
        _update_values(host_interface_ref, host_interfaces_values)
        host_interface_ref.save(session=session)
        if host_interfaces_values.get('vf'):
            _update_host_interface_vf_info(context,
                                           host_ref.id,
                                           host_interface_ref.id,
                                           host_interfaces_values.get('vf'),
                                           session)
        _update_host_interface_ips_info(
            context, host_interface_ref.id,
            host_interfaces_values.get('ip_list', []),
            session)

        if network.get('assigned_networks', []):
            ip_list = network.get('ip_list', [])
            merged_assigned_networks = \
                merge_networks_for_unifiers(
                    values['cluster'],
                    network['assigned_networks'],
                    session)
            _assign_networks_ip_for_add_host(
                context, session,
                host_id, values,
                host_ref,
                host_interface_ref,
                ip_list,
                merged_assigned_networks,
                network)


def _assign_networks_ip_for_add_host(context, session, host_id, values,
                                     host_ref,
                                     host_interface_ref, ip_list,
                                     merged_assigned_networks,
                                     network):
    for networks_plane in merged_assigned_networks:
        network_plane_ids = \
            networks_plane['network_id'].split(',')
        network_plane_names = \
            networks_plane['name'].split(',')
        network_plane_ip = networks_plane.get('ip')
        if network_plane_ip:
            check_ip_exist(
                values['cluster'],
                network_plane_ip,
                session, object=host_id,
                host_id=host_id)
        else:
            same_cidr_list = []
            if len(network_plane_names) == 1:
                network_plane_ip = \
                    according_to_cidr_distribution_ip_by_net_id(
                        values['cluster'],
                        network_plane_ids[0],
                        session,
                        ip_list=ip_list,
                        same_cidr_list=same_cidr_list)
            else:
                same_cidr_list = \
                    get_same_cidr_of_networks(network_plane_names,
                                              values['cluster'],
                                              session)
                network_plane_ip = \
                    according_to_cidr_distribution_ip_by_net_id(
                        values['cluster'],
                        network_plane_ids[0],
                        session,
                        ip_list=ip_list,
                        same_cidr_list=same_cidr_list)
        if 'MANAGEMENT' in network_plane_names:
            change_host_name(context, values,
                             network_plane_ip,
                             host_ref)
            # management_ip = network_plane_ip
        is_dataplane = True if networks_plane.get(
            'network_type') == 'DATAPLANE' else False
        _add_assigned_networks_data(
            context, network, values['cluster'],
            host_interface_ref, network_plane_ids,
            is_dataplane, network_plane_ip, session)


def _assign_networks_ip(context, session, host_id, values, host_ref,
                        host_interface_ref, host_network_scenarios, ip_list,
                        merged_assigned_networks, network):
    for networks_plane in merged_assigned_networks:
        network_plane_ids = \
            networks_plane['network_id'].split(',')
        network_plane_names = \
            networks_plane['name'].split(',')
        network_plane_ip = networks_plane.get('ip')
        if network_plane_ip:
            if (networks_plane.get('network_type') == 'DATAPLANE' and
                    host_network_scenarios == 'sdn-hierarchical'):
                network_plane_ip = ''
            else:
                check_ip_exist(
                    values['cluster'],
                    network_plane_ip,
                    session, object=host_id,
                    host_id=host_id)
        else:
            tmp_network_plane = \
                network_with_same_cidr_vlan(
                    values['cluster'],
                    network_plane_names[0],
                    network['assigned_networks'])
            if tmp_network_plane:
                network_plane_ip = \
                    tmp_network_plane.get('ip')
            elif networks_plane.get(
                    'network_type') == 'DATAPLANE' and \
                    dataplane_no_ip(
                        network.get('vswitch_type'),
                        host_network_scenarios):
                network_plane_ip = ''
            else:
                same_cidr_list = []
                if len(network_plane_names) == 1:
                    network_plane_ip = \
                        according_to_cidr_distribution_ip_by_net_id(
                            values['cluster'],
                            network_plane_ids[0],
                            session,
                            ip_list=ip_list,
                            same_cidr_list=same_cidr_list)
                else:
                    same_cidr_list = \
                        get_same_cidr_of_networks(network_plane_names,
                                                  values['cluster'],
                                                  session)
                    network_plane_ip = \
                        according_to_cidr_distribution_ip_by_net_id(
                            values['cluster'],
                            network_plane_ids[0],
                            session,
                            ip_list=ip_list,
                            same_cidr_list=same_cidr_list)

        if 'MANAGEMENT' in network_plane_names:
            change_host_name(context, values,
                             network_plane_ip,
                             host_ref)
            # management_ip = network_plane_ip
        is_dataplane = True if networks_plane.get(
            'network_type') == 'DATAPLANE' else False
        _add_assigned_networks_data(
            context, network, values['cluster'],
            host_interface_ref, network_plane_ids,
            is_dataplane, network_plane_ip, session)


@retry
def auto_assigned_ips_for_paas_host(
        context, network_id, ip_nums, host_id=None):
    session = get_session()
    assigned_ips = []
    if not host_id:
        return according_to_cidr_distribution_ips_by_net_id(
            network_id, session, num=ip_nums)

    same_cidr_net_ip = get_same_cidr_net_ip_on_host(
        context, network_id, host_id)
    if same_cidr_net_ip:
        assigned_ips.append(same_cidr_net_ip)
    num = ip_nums - len(assigned_ips)
    if num > 0:
        network_plane_ips = \
            according_to_cidr_distribution_ips_by_net_id(
                network_id, session, num=ip_nums)
        assigned_ips.extend(network_plane_ips)
    return assigned_ips


def get_same_cidr_net_ip_on_host(context, network_id, host_id):
    network_plane_ip = ''
    host_interfaces = get_host_interface(context, host_id)
    for interface in host_interfaces:
        if getattr(interface, 'assigned_networks', []):
            tmp_network_plane = network_with_same_cidr_vlan_by_net_id(
                context, network_id,
                getattr(interface, 'assigned_networks'))
            if tmp_network_plane:
                network_plane_ip = tmp_network_plane.get('ip')
                break
    return network_plane_ip


def network_with_same_cidr_vlan_by_net_id(
        context, network_id, assigned_networks):
    network_plane = {}
    net_detail = _column_networks_get(
        context, ['id', 'name', 'ip_ranges', 'vlan_id', 'ip_version'],
        filters={'id': network_id})[0]
    cidr_vlan_dict = {}
    for ip_range in net_detail['ip_ranges']:
        cidr_vlan_dict[ip_range['cidr']] = \
            ip_range['vlan_id'] or net_detail['vlan_id'] or ''
    for assigned_network in assigned_networks:
        tmp_network_detail = _column_networks_get(
            context, ['id', 'name', 'ip_ranges', 'vlan_id', 'ip_version'],
            filters={'id': assigned_network['network_id']})[0]
        if tmp_network_detail['ip_version'] != net_detail['ip_version']:
            continue
        tmp_cidr_vlan_dict = {}
        for ip_range in tmp_network_detail['ip_ranges']:
            tmp_cidr_vlan_dict[ip_range['cidr']] = \
                ip_range['vlan_id'] or tmp_network_detail['vlan_id'] or ''
        if net_detail['id'] != tmp_network_detail['id']:
            if cidr_vlan_dict == tmp_cidr_vlan_dict:
                network_plane = assigned_network
                break
        else:
            return assigned_network
    return network_plane


@retry
def _host_get(context, host_id, session=None, force_show_deleted=False):
    """Get an host or raise if it does not exist."""
    _check_host_id(host_id)
    session = session or get_session()

    try:
        query = session.query(models.Host).filter_by(id=host_id)
        # filter out deleted items if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)

        host = query.one()

    except sa_orm.exc.NoResultFound:
        msg = "No host found with ID %s" % host_id
        LOG.debug(msg)
        raise exception.NotFound(msg)

    return host


def host_get(context, host_id, session=None, force_show_deleted=False):
    host = _host_get(context, host_id, session=session,
                     force_show_deleted=force_show_deleted)
    return host


def _update_host_table(session, host_id, values):
    query = session.query(models.Host).filter_by(id=host_id)
    query.update(values)


@retry
def get_host_interface_ips(context, interface_id, session=None):
    session = session or get_session()
    ip_list = []
    host_interface_ips_query = \
        session.query(models.HostInterfaceIPs).filter_by(
            interface_id=interface_id).filter_by(deleted=False)
    host_interface_ips = host_interface_ips_query.all()
    for ip_item in host_interface_ips:
        ip_list.append({
            'ip': ip_item.ip,
            'netmask': ip_item.netmask,
            'gateway': ip_item.gateway,
            'is_exist': ip_item.is_exist})
    return ip_list


@retry
def get_host_interface_ips_by_filter(context, filter_by):
    session = get_session()
    # ip_list = []
    host_interface_ips_query = \
        session.query(models.HostInterfaceIPs).filter_by(
            **filter_by).filter_by(deleted=False)
    host_interface_ips = host_interface_ips_query.all()
    return host_interface_ips


@retry
def get_host_interface(context, host_id, mac=None, session=None,
                       force_show_deleted=False):
    session = session or get_session()
    try:
        query = session.query(models.HostInterface).filter_by(host_id=host_id)
        if mac:
            query = query.filter_by(mac=mac)

        # filter out deleted items if context disallows it
        if not force_show_deleted:
            query = query.filter_by(deleted=False)

        host_interface = query.all()
        pf_host_interface = []
        for interface in host_interface:
            interface.ip_list = []
            if not interface.is_vf:
                interface_openvswitch_type = ''
                pf_host_interface.append(interface)
                assigned_networks_list = []
                assignnetwork_query = \
                    session.query(models.AssignedNetworks).filter_by(
                        interface_id=interface.id).filter_by(deleted=False)
                assignnetwork_list = assignnetwork_query.all()
                for assignnetwork in assignnetwork_list:
                    openvswitch_type = ''
                    query_network = \
                        session.query(models.Network).filter_by(
                            id=assignnetwork.network_id).filter_by(
                            deleted=False).first()
                    query_network_ip_ranges = \
                        session.query(models.IpRange).filter_by(
                            network_id=assignnetwork.network_id).filter_by(
                            deleted=False)
                    query_network_ip_ranges_list = query_network_ip_ranges.all()
                    cidr_list = []
                    for ip_range in query_network_ip_ranges_list:
                        if ip_range.cidr:
                            cidr_list.append(ip_range.cidr)
                    cidr_list = list(set(cidr_list))
                    if query_network:
                        assigned_ip = assignnetwork.ip
                        if assigned_ip is None:
                            assigned_ip = ''
                        assigned_networks_info = \
                            {'name': query_network.name,
                             'ip': assigned_ip,
                             'type': query_network.network_type,
                             'network_type': query_network.network_type,
                             'is_default_gw': query_network.is_default_gw,
                             'cidr': cidr_list,
                             'network_id': query_network.id,
                             'dvs_nic_form': assignnetwork.dvs_nic_form,
                             'enable_hw_offload':
                                 assignnetwork.enable_hw_offload,
                             'is_default_stack': getattr(
                                 query_network, 'is_default_stack', 0)}

                        if query_network.network_type in ['DATAPLANE']:
                            openvswitch_type = assignnetwork.vswitch_type
                            interface_openvswitch_type = openvswitch_type
                        assigned_networks_info['vswitch_type'] = \
                            openvswitch_type
                        assigned_networks_list.append(assigned_networks_info)
                interface.assigned_networks = assigned_networks_list
                interface.vswitch_type = interface_openvswitch_type

                interface.ip_list = get_host_interface_ips(
                    context, interface.id, session)

                if interface.is_support_vf:
                    vf_infos = [inter.to_dict() for inter in host_interface
                                if inter.parent_id == interface.id]
                    interface.vf = sorted(vf_infos,
                                          key=lambda x: x["vf_index"])

    except sa_orm.exc.NoResultFound:
        msg = "No host found with ID %s" % host_id
        LOG.debug(msg)
        raise exception.NotFound(msg)

    return pf_host_interface


@retry
def get_host_interface_mac(context, mac, session=None,
                           force_show_deleted=False):
    session = session or get_session()
    try:
        query = session.query(models.HostInterface).filter_by(
            mac=mac).filter_by(deleted=False).filter_by(is_vf=False)
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)

        host_interface = query.all()
        for interface in host_interface:
            list = []
            assignnetwork_query = \
                session.query(models.AssignedNetworks).filter_by(
                    interface_id=interface.id).filter_by(deleted=False)
            assignnetwork_list = assignnetwork_query.all()
            for assignnetwork in assignnetwork_list:
                query_network_name = \
                    session.query(models.Network).filter_by(
                        id=assignnetwork.network_id).filter_by(
                        deleted=False).one()
                list.append(query_network_name.name)
            interface.assigned_networks = list

    except sa_orm.exc.NoResultFound:
        msg = "No mac found with %s" % mac
        LOG.debug(msg)
        raise exception.NotFound(msg)

    return host_interface


@retry
def get_assigned_network(context, interface_id, network_id,
                         session=None, force_show_deleted=False):
    session = session or get_session()
    try:
        query = \
            session.query(models.AssignedNetworks).filter_by(
                interface_id=interface_id).filter_by(
                network_id=network_id).filter_by(deleted=False)
        host_assigned_network = query.one()
    except sa_orm.exc.NoResultFound:
        msg = "No assigned_network found with interface %s and \
                network %s" % (interface_id, network_id)
        LOG.debug(msg)
        raise exception.NotFound(msg)

    return host_assigned_network


@retry
def delete_host_role(context, host_id, session=None):
    session = session or get_session()
    try:
        query = session.query(models.HostRole).filter_by(
            host_id=host_id).filter_by(deleted=False)
        host_roles = query.all()
        for host_role in host_roles:
            host_role.delete(session=session)
    except sa_orm.exc.NoResultFound:
        msg = "No host found with ID %s" % host_id
        LOG.debug(msg)
        raise exception.NotFound(msg)


@retry
def delete_host_cluster(context, host_id, session=None):
    update_hwinfo_change(context)
    session = session or get_session()
    try:
        query = session.query(models.ClusterHost).filter_by(
            host_id=host_id).filter_by(deleted=False)
        host_clusters = query.all()
        for host_cluster in host_clusters:
            host_cluster.delete(session=session)
    except sa_orm.exc.NoResultFound:
        msg = "No host found with ID %s" % host_id
        LOG.debug(msg)
        raise exception.NotFound(msg)


@retry
def add_interface(interface, session=None):
    context = None
    update_hwinfo_change(context)
    if session:
        return _add_interface(interface, session)
    else:
        session = get_session()
        with session.begin():
            return _add_interface(interface, session)


def _add_interface(interface, session):
    host_interface_ref = models.HostInterface()
    host_interface_ref.update(interface)
    _update_values(host_interface_ref, interface)
    host_interface_ref.save(session=session)
    return host_interface_ref


@retry
def add_host_interface(context, values):
    update_hwinfo_change(context)
    pf_interface = values.get('pf_interface', {})
    vf_interfaces = values.get('vf_interfaces', [])
    session = get_session()
    try:
        with session.begin():
            host_interface_ref = models.HostInterface()
            host_interface_ref.update(pf_interface)
            _update_values(host_interface_ref, pf_interface)
            host_interface_ref.save(session=session)
            if vf_interfaces:
                _update_host_interface_vf_info(context,
                                               pf_interface['host_id'],
                                               host_interface_ref.id,
                                               vf_interfaces, session)
    except sa_orm.exc.NoResultFound:
        msg = ("Add host interface record failed! pf: %s, vf: %s"
               % (pf_interface, vf_interfaces))
        LOG.debug(msg)
        raise exception.NotFound(msg)


def interface_update_cols_check(interface):
    if 'id' not in interface:
        msg = ("Interface 'id' must be given when update: %s"
               % interface)
        LOG.error(msg)
        raise exception.Forbidden(msg)
    not_support_update_cols = ('name', 'host_id')
    for col_name in not_support_update_cols:
        if col_name in interface:
            interface.pop(col_name)


def bond_interface_update_slaves_check(bond_interface_meta,
                                       db_bond_interface,
                                       interfaces_id_meta):
    slave_nics = (bond_interface_meta.get('slaves') or
                  db_bond_interface['slaves'] or [])
    bond_name = db_bond_interface['name']
    for slave_nic in slave_nics:
        query = get_host_interfaces(
            host_id=db_bond_interface["host_id"],
            interface_name=slave_nic)
        if not query:
            msg = ("Can't find slave %s of interface %s"
                   % (slave_nic, bond_interface_meta))
            LOG.error(msg)
            raise exception.NotFound(msg)
        slave_ref = query[0]
        if slave_ref["id"] not in interfaces_id_meta:
            msg = ("Slave nic info %s must be given when update"
                   "'trunk_enabled' of bond %s" % (slave_nic, bond_name))
            LOG.error(msg)
            raise exception.Forbidden(msg)
        if (interfaces_id_meta[slave_ref["id"]].get("trunk_enabled") !=
                bond_interface_meta['trunk_enabled']):
            msg = ("'trunk_enabled' shoud be same for bond %s"
                   " and its slave nic %s" % (
                       bond_name, slave_nic))
            LOG.error(msg)
            raise exception.Forbidden(msg)


def _update_interfaces(interface_list, session):
    interfaces_id_meta = None
    for interface in interface_list:
        interface_update_cols_check(interface)
        interface_id = interface['id']
        query = get_host_interfaces(interface_id=interface_id, session=session)
        if not query:
            msg = ("Can't find interface in db: %s" % interface)
            LOG.error(msg)
            raise exception.NotFound(msg)
        host_interface_ref = query[0]
        nic_type = interface.get('type') or host_interface_ref['type']
        if ('trunk_enabled' in interface and interface['trunk_enabled'] !=
                host_interface_ref['trunk_enabled'] and
                nic_type == 'bond'):
            if not interfaces_id_meta:
                interfaces_id_meta = {interface["id"]: interface for
                                      interface in interface_list}
            bond_interface_update_slaves_check(interface,
                                               host_interface_ref,
                                               interfaces_id_meta)
        host_interface_ref.update(interface)
        _update_values(host_interface_ref, interface)
        host_interface_ref.save(session=session)


# interface_list = [interface1, interface2]
# id must be in interface, and name and host_id can't update
@retry
@utils.no_4byte_params
def update_interfaces(interface_list, session=None):
    context = None
    update_hwinfo_change(context)
    if not interface_list:
        return
    if session:
        _update_interfaces(interface_list, session)
    else:
        session = get_session()
        with session.begin():
            _update_interfaces(interface_list, session)
    session.close()


@retry
def add_host_interface_vf_info(context, host_id, pf_interface_id, vf_values):
    """Add an vf interface from the vf_values dictionary."""
    session = get_session()
    return _update_host_interface_vf_info(context, host_id, pf_interface_id,
                                          vf_values, session)


@retry
def delete_host_interface_ips(context, interface_id, session=None, ip=None):
    session = session or get_session()
    try:
        if ip:
            query = session.query(models.HostInterfaceIPs).filter_by(
                ip=ip).filter_by(deleted=False)
        else:
            query = session.query(models.HostInterfaceIPs).filter_by(
                interface_id=interface_id).filter_by(deleted=False)
        host_interface_ips = query.all()
        for host_interface_ip in host_interface_ips:
            host_interface_ip.delete(session=session)
    except sa_orm.exc.NoResultFound:
        msg = "No interface found with host interface ID %s" % interface_id
        LOG.debug(msg)
        raise exception.NotFound(msg)


@retry
def delete_host_interface_ips_by_ids(context, ids):
    session = get_session()
    try:
        query = session.query(models.HostInterfaceIPs).filter(
            models.HostInterfaceIPs.id.in_(ids)).filter_by(deleted=False)
        host_interface_ips = query.all()
        for host_interface_ip in host_interface_ips:
            host_interface_ip.delete(session=session)
    except sa_orm.exc.NoResultFound:
        msg = "Delete host_interface_ips failed with ids: %s" % ids
        LOG.debug(msg)
        raise exception.NotFound(msg)


def delete_host_interface(context, host_id, session=None, filters=None):
    update_hwinfo_change(context)
    _delete_host_interface(context, host_id, session=session, filters=filters)


@retry
def _delete_host_interface(context, host_id, session=None, filters=None):
    session = session or get_session()
    try:
        filters = filters or {}
        filters['deleted'] = False
        query = session.query(models.HostInterface).filter_by(
            host_id=host_id).filter_by(**filters)
        host_interface = query.all()
        for interface in host_interface:
            delete_host_interface_ips(context, interface.id, session)
            interface.delete(session=session)
    except sa_orm.exc.NoResultFound:
        msg = "No host found with ID %s" % host_id
        LOG.debug(msg)
        raise exception.NotFound(msg)


@retry
def delete_vf_interfaces_by_parent_id(pf_interface_id):
    session = get_session()
    try:
        query = session.query(models.HostInterface).filter_by(
            deleted=False).filter_by(parent_id=pf_interface_id)
        vf_interfaces = query.all()
        for interface in vf_interfaces:
            interface.delete(session=session)
    except sa_orm.exc.NoResultFound:
        msg = "No interface found with parent ID %s" % pf_interface_id
        LOG.debug(msg)
        raise exception.NotFound(msg)


@retry
def get_vf_interfaces_by_host_id(host_id):
    session = get_session()
    filters = {'host_id': host_id, 'is_vf': True, 'deleted': False}
    query = session.query(models.HostInterface).filter_by(**filters)
    vf_interfaces = query.all()
    return vf_interfaces


@retry
def delete_interface_by_id(interface_id):
    context = None
    update_hwinfo_change(context)
    session = get_session()
    try:
        query = session.query(models.HostInterface).filter_by(
            deleted=False).filter_by(id=interface_id)
        query_interfaces = query.all()
        for interface in query_interfaces:
            interface.delete(session=session)
    except sa_orm.exc.NoResultFound:
        msg = "No interface found with ID %s" % interface_id
        LOG.debug(msg)
        raise exception.NotFound(msg)


@retry
def _get_assigned_networks_by_networks_id(networks_id, session=None):
    if not networks_id:
        return []
    session = session or get_session()
    try:
        filters_by = {'deleted': False}
        query = session.query(models.AssignedNetworks).filter_by(**filters_by).\
            filter(models.AssignedNetworks.network_id.in_(networks_id))
        assigned_networks = query.all()
    except sa_orm.exc.NoResultFound:
        msg = "No network found with ID %s" % networks_id
        LOG.debug(msg)
        raise exception.NotFound(msg)
    return assigned_networks


def get_assigned_networks_by_networks_id(networks_id):
    assigned_networks = \
        _get_assigned_networks_by_networks_id(networks_id)
    return assigned_networks


@retry
def _get_hosts_id_by_interfaces_id(interfaces_id, session=None):
    if not interfaces_id:
        return []
    session = session or get_session()
    hosts_id = []
    host_interfaces = []
    try:
        filters_by = {'deleted': False}
        query = session.query(models.HostInterface).filter_by(**filters_by). \
            filter(models.HostInterface.id.in_(interfaces_id))
        host_interfaces = query.all()
    except sa_orm.exc.NoResultFound:
        msg = "No hosts found with interfaces ID %s" % interfaces_id
        LOG.debug(msg)
        raise exception.NotFound(msg)
    for interface in host_interfaces:
        if interface['host_id'] not in hosts_id:
            hosts_id.append(interface['host_id'])
    return hosts_id


def get_hosts_id_by_interfaces_id(interfaces_id):
    hosts_id = \
        _get_hosts_id_by_interfaces_id(interfaces_id)
    return hosts_id


@retry
def get_hosts_id_by_network_id(network_id):
    session = get_session()
    assign_networks = _get_assigned_networks_by_networks_id(
        [network_id], session=session)
    interfaces_id = [assign_net['interface_id']
                     for assign_net in assign_networks]
    hosts_id = \
        _get_hosts_id_by_interfaces_id(interfaces_id, session=session)
    return hosts_id


@retry
def get_assigned_networks(filters={}):
    session = get_session()
    filters_by = {'deleted': False}
    for key in filters:
        if key in models.AssignedNetworks.__table__.columns.keys():
            filters_by.update({key: filters[key]})

    interface_ids = []
    if 'interface_id' not in filters and 'host_id' in filters:
        query = session.query(models.HostInterface).filter_by(
            host_id=filters['host_id']).filter_by(deleted=False)
        host_interface = query.all()
        for interface in host_interface:
            interface_ids.append(interface.id)
    if interface_ids:
        query = session.query(models.AssignedNetworks).filter_by(
            **filters_by).filter(models.AssignedNetworks.interface_id.in_(
                interface_ids))
    else:
        query = session.query(models.AssignedNetworks).filter_by(**filters_by)

    assigned_networks = query.all()
    assign_networks = [assigned_network.to_dict()
                       for assigned_network in assigned_networks]
    return assign_networks


# used by factory_reconfig
@retry
def update_assigned_networks_by_id(context, assigned_networks_id_dict):
    update_hwinfo_change(context)
    ids = assigned_networks_id_dict.keys()
    session = get_session()
    try:
        with session.begin():
            filters_by = {'deleted': False}
            query = session.query(models.AssignedNetworks).filter_by(
                **filters_by).filter(models.AssignedNetworks.id.in_(ids))
            for assigned_network_ref in query.all():
                id = assigned_network_ref.id
                assigned_network_ref.update(assigned_networks_id_dict[id])
    except Exception as e:
        msg = utils.exception_to_str(e)
        LOG.error(msg)
        raise exception.Invalid(msg)


def delete_assigned_networks(context, interface_id, session=None,
                             network_id=None):
    update_hwinfo_change(context)
    _delete_assigned_networks(context, interface_id, session=session,
                              network_id=network_id)


@retry
def _delete_assigned_networks(context, interface_id, session=None,
                              network_id=None):
    session = session or get_session()
    try:
        if network_id:
            query = session.query(models.AssignedNetworks).filter_by(
                interface_id=interface_id).filter_by(
                network_id=network_id).filter_by(deleted=False)
        else:
            query = session.query(models.AssignedNetworks).filter_by(
                interface_id=interface_id).filter_by(deleted=False)
        assigned_networks = query.all()
        for assigned_network in assigned_networks:
            assigned_network.delete(session=session)

    except sa_orm.exc.NoResultFound:
        msg = "No interface found with ID %s" % interface_id
        LOG.debug(msg)
        raise exception.NotFound(msg)


def delete_assigned_networks_by_network_id(context, network_id,
                                           session=None):
    update_hwinfo_change(context)
    _delete_assigned_networks_by_network_id(context, network_id,
                                            session=session)


@retry
def _delete_assigned_networks_by_network_id(context, network_id,
                                            session=None):
    session = session or get_session()
    try:
        query = session.query(models.AssignedNetworks).filter_by(
            network_id=network_id).filter_by(deleted=False)
        assigned_networks = query.all()
        for assigned_network in assigned_networks:
            assigned_network.delete(session=session)

    except sa_orm.exc.NoResultFound:
        msg = "Delete assigned_networks by network_id %s" % network_id
        LOG.warn(msg)
        raise exception.NotFound(msg)


def add_assigned_networks(context, assigned_networks, session=None):
    update_hwinfo_change(context)
    _add_assigned_networks(context, assigned_networks, session=session)


@retry
def _add_assigned_networks(context, assigned_networks, session=None):
    session = session or get_session()
    for assigned_network in assigned_networks:
        network_id = assigned_network['network_id']
        interface_id = assigned_network['interface_id']
        ip = assigned_network.get('ip', '')
        filters = {'interface_id': interface_id,
                   'network_id': network_id,
                   'ip': ip}
        assigned_nets = get_assigned_networks(filters=filters)
        if assigned_nets:
            continue
        assigned_networks_ref = models.AssignedNetworks()
        assigned_networks_ref.update(assigned_network)
        _update_values(assigned_networks_ref, assigned_network)
        assigned_networks_ref.save(session=session)


@retry
def get_os_version(context, version_id, session=None,
                   force_show_deleted=False):
    session = session or get_session()
    try:
        query = session.query(models.Version).filter_by(id=version_id)

        # filter out deleted items if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)

        os_version = query.one()

    except sa_orm.exc.NoResultFound:
        msg = "No version found with ID %s" % version_id
        LOG.debug(msg)
        raise exception.NotFound(msg)

    return os_version


def host_add(context, values):
    """Add an host from the values dictionary."""
    return _host_update(context, values, None)


@retry
def host_destroy(context: Any, host_id: str) -> models.Host:
    """Destroy the host or raise if it does not exist."""
    session = get_session()
    with session.begin():
        session.query(models.HeartBeat).filter_by(
            host_id=host_id).filter_by(deleted=False).delete()
        host_ref = _host_get(context, host_id, session=session)
        external_static_routes_delete(context, [host_id], session=session)
        host_interfaces = get_host_interface(context, host_id, None, session)
        if host_interfaces:
            for host_interface_info in host_interfaces:
                _delete_assigned_networks(context, host_interface_info.id)
        _delete_host_interface(context, host_id, session=session)
        session.query(models.TaskHost).filter_by(host_id=host_id).delete()
        host_ref.delete(session=session)

        discover_hosts = discover_host_get_by_host_id(context,
                                                      host_id,
                                                      session=session)
        for discover_host in discover_hosts:
            discover_host_ref = _discover_host_get(context,
                                                   discover_host['id'],
                                                   session=session)
            discover_host_ref.delete(session=session)
        host_patch_history_destroy_use_host_id(context, host_id,
                                               session=session)

        logical_volume_delete(context, {'host_id': host_id})
        delete_host_version_member(context, {'host_id': host_id}, session=session)
        target_status_delete_by_host(context, host_id)
        del_version_dispatch_status(hosts_id=[host_id], session=session)
        paas_node_delete(context, host_id=host_id)
        host_config_refs = _host_config_get(context, {}, session)
        for ref in host_config_refs:
            if ref.host_id == host_id:
                ref.delete(session=session)
        host_versions = list_host_version_history(
            context, {'host_id': host_id})
        for host_version in host_versions:
            host_version_history_destroy(context, host_version['id'])
    return host_ref


def host_update(context, host_id, values):
    """
    Set the given properties on an host and update it.

    :raises NotFound if host does not exist.
    """
    return _host_update(context, values, host_id)


def discover_host_add(context, values):
    """Add an discover host from the values dictionary."""
    return _discover_host_update(context, values, None)


def discover_host_update(context, discover_host_id, values):
    """
    Set the given properties on an discover host and update it.

    :raises NotFound if host does not exist.
    """
    return _discover_host_update(context, values, discover_host_id)


@retry
@utils.no_4byte_params
def _discover_host_update(context, values, discover_host_id):
    """
    Used internally by discover_host_add and discover_host_update

    :param context: Request context
    :param values: A dict of attributes to set
    :param discover_host_id: If None, create the discover host,
    otherwise, find and update it
    """
    # NOTE(jbresnah) values is altered in this so a copy is needed
    values = values.copy()
    session = get_session()
    with session.begin():
        if discover_host_id:
            discover_host_ref = \
                _discover_host_get(context, discover_host_id, session=session)

        else:
            discover_host_ref = models.DiscoverHost()

        if discover_host_id:
            # Don't drop created_at if we're passing it in...
            _drop_protected_attrs(models.DiscoverHost, values)
            # NOTE(iccha-sethi): updated_at must be explicitly set in case
            #                   only ImageProperty table was modifited
            values['updated_at'] = timeutils.utcnow()

        if discover_host_id:
            if values.get('id', None):
                del values['id']
            discover_host_ref.update(values)
            _update_values(discover_host_ref, values)
            try:
                discover_host_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("Node ID %s already exists!"
                                          % values['id'])
        else:
            discover_host_ref.update(values)
            _update_values(discover_host_ref, values)
            try:
                discover_host_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("Node ID %s already exists!"
                                          % values['id'])

    return discover_host_get(context, discover_host_ref.id)


@retry
def _discover_host_get(context, discover_host_id, session=None,
                       force_show_deleted=False):
    """Get an host or raise if it does not exist."""

    session = session or get_session()
    try:
        query = session.query(models.DiscoverHost).filter_by(
            id=discover_host_id)

        # filter out deleted items if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)
        discover_host = query.one()
        return discover_host
    except sa_orm.exc.NoResultFound:
        msg = "No discover_host found with ID %s" % discover_host_id
        LOG.debug(msg)
        raise exception.NotFound(msg)


@retry
def discover_host_get_by_host_id(context, host_id, session=None,
                                 force_show_deleted=False):

    session = session or get_session()
    discover_hosts = []
    query = session.query(models.DiscoverHost).filter_by(host_id=host_id)
    if not force_show_deleted and not context.can_see_deleted:
        query = query.filter_by(deleted=False)
    for discover_host in query.all():
        discover_host_dict = discover_host.to_dict()
        discover_hosts.append(discover_host_dict)

    return discover_hosts


def discover_host_get(context, discover_host_id, session=None,
                      force_show_deleted=False):
    discover_host = _discover_host_get(context, discover_host_id,
                                       session=session,
                                       force_show_deleted=force_show_deleted)
    return discover_host


@retry
def discover_host_destroy(context, host_id):
    """Destroy the discover host or raise if it does not exist."""
    session = get_session()
    with session.begin():
        host_ref = _discover_host_get(context, host_id, session=session)
        host_ref.delete(session=session)
        LOG.info("discover host %s delete successfully!" % host_id)
    return host_ref


@retry
def discover_host_get_all(context, filters=None, marker=None, limit=None,
                          sort_key=None, sort_dir=None):

    sort_key = ['created_at'] if not sort_key else ([sort_key] if isinstance(sort_key, str) else sort_key)

    default_sort_dir = 'desc'

    if not sort_dir:
        sort_dir = [default_sort_dir] * len(sort_key)
    elif isinstance(sort_dir, str):
        sort_dir = [sort_dir] * len(sort_key)

    filters = copy.deepcopy(filters) if filters else {}

    showing_deleted = 'changes-since' in filters or filters.get('deleted',
                                                                False)
    marker_discover_host = None
    if marker is not None:
        marker_discover_host =\
            _discover_host_get(context,
                               marker,
                               force_show_deleted=showing_deleted)

    for key in ['created_at', 'id']:
        if key not in sort_key:
            sort_key.append(key)
            sort_dir.append(default_sort_dir)

    session = get_session()
    discover_hosts = []

    if 'cluster_id' in filters:
        cluster_id = filters.pop('cluster_id')
        sql = session.query(models.DiscoverHost).filter(
            models.DiscoverHost.deleted == _SQL_UNDELETED_FLAG,
            models.DiscoverHost.cluster_id == cluster_id
        )
        query = sql.all()
        for host in query:
            host_dict = dict(host._mapping)
            discover_hosts.append(host_dict)
        return discover_hosts

    query = session.query(models.DiscoverHost).filter_by(
        deleted=showing_deleted)
    query = _paginate_query(query, models.DiscoverHost, limit,
                            sort_key,
                            marker=marker_discover_host,
                            sort_dir=None,
                            sort_dirs=sort_dir)

    for discover_host in query.all():
        discover_host = discover_host.to_dict()
        discover_hosts.append(discover_host)
    return discover_hosts


@retry
def get_discover_host_detail(context, discover_host_id, session=None,
                             force_show_deleted=False):
    '''
    '''
    session = session or get_session()
    try:
        query = session.query(models.DiscoverHost).filter_by(
            id=discover_host_id, deleted=False)
        # filter out deleted items if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)
        discover_host = query.one()
    except sa_orm.exc.NoResultFound:
        msg = "No host found with ID %s" % discover_host_id
        LOG.debug(msg)
        raise exception.NotFound(msg)

    return discover_host


def _check_cluster_id(cluster_id):
    """
    check if the given project id is valid before executing operations. For
    now, we only check its length. The original purpose of this method is
    wrapping the different behaviors between MySql and DB2 when the project id
    length is longer than the defined length in database model.
    :param cluster_id: The id of the project we want to check
    :return: Raise NoFound exception if given project id is invalid
    """
    if (cluster_id and
            len(cluster_id) > models.Cluster.id.property.columns[0].type.length):
        raise exception.NotFound()


@retry
def delete_cluster_host(context, cluster_id, session=None):
    session = session or get_session()
    try:
        query = session.query(models.ClusterHost).filter_by(
            cluster_id=cluster_id).filter_by(deleted=False)
        cluster_host = query.all()
        for host in cluster_host:
            host.delete(session=session)
    except sa_orm.exc.NoResultFound:
        msg = "No host found with ID %s" % cluster_id
        LOG.debug(msg)
        raise exception.NotFound(msg)


@retry
def delete_cluster_host_by_host_id(context, cluster_id, host_id, session=None):
    session = session or get_session()
    try:
        query = session.query(models.ClusterHost).filter_by(
            cluster_id=cluster_id).filter_by(host_id=host_id).filter_by(
            deleted=False)
        cluster_host = query.all()
        for host in cluster_host:
            host.delete(session=session)
    except sa_orm.exc.NoResultFound:
        msg = "No host found with ID %s" % cluster_id
        LOG.debug(msg)
        raise exception.NotFound(msg)


@retry
def add_cluster_networks(cluster_networks, session=None):
    session = session or get_session()
    for cluster_network in cluster_networks:
        filters = {'cluster_id': cluster_network['cluster_id'],
                   'network_id': cluster_network['network_id'],
                   'deleted': False}
        query = session.query(models.ClusterNetwork).filter_by(
            **filters)
        if query.all():
            continue
        cluster_network_ref = models.ClusterNetwork()
        cluster_network_ref.update(cluster_network)
        _update_values(cluster_network_ref, cluster_network)
        cluster_network_ref.save(session=session)


@retry
def delete_cluster_network(context, cluster_id, session=None):
    session = session or get_session()
    try:
        query = session.query(models.ClusterNetwork).filter_by(
            cluster_id=cluster_id).filter_by(deleted=False)
        cluster_network = query.all()
        for network in cluster_network:
            network.delete(session=session)
    except sa_orm.exc.NoResultFound:
        msg = "No network found with Cluster ID %s" % cluster_id
        LOG.debug(msg)
        raise exception.NotFound(msg)


@retry
def delete_cluster_network_with_network_id(context, network_id, session=None):
    session = session or get_session()
    try:
        query = session.query(models.ClusterNetwork).filter_by(
            network_id=network_id).filter_by(deleted=False)
        cluster_network = query.all()
        for network in cluster_network:
            network.delete(session=session)
    except sa_orm.exc.NoResultFound:
        msg = "No network found with Network ID %s" % network_id
        LOG.debug(msg)
        raise exception.NotFound(msg)


@retry
def delete_cluster_network_with_cluster_id_and_network_id(
        context, cluster_id, network_id, session=None):
    session = session or get_session()
    try:
        query = session.query(models.ClusterNetwork).filter_by(
            network_id=network_id, cluster_id=cluster_id).filter_by(
            deleted=False)
        cluster_network = query.one()
        if cluster_network:
            cluster_network.delete(session=session)
    except sa_orm.exc.NoResultFound:
        msg = "No network found with Network ID %s" % network_id
        LOG.debug(msg)
        raise exception.NotFound(msg)


@retry
@utils.no_4byte_params
def _cluster_update(context, values, cluster_id):
    """
    Used internally by cluster_add and project_update

    :param context: Request context
    :param values: A dict of attributes to set
    :param cluster_id: If None, create the project,
        otherwise, find and update it
    """

    # NOTE(jbresnah) values is altered in this so a copy is needed
    if not values:
        raise exception.Invalid()

    values = values.copy()
    hosts_values = dict()
    interfaces_values = dict()

    session = get_session()
    with session.begin():
        if cluster_id:
            project_ref = _cluster_get(context, cluster_id, session=session)
        else:
            project_ref = models.Cluster()
            # host_ref = models.Host()

        # parse the range params
        parse_range_params(values)

        # save host info
        save_cluster_host_info(values, context, session)

        if cluster_id:
            # Don't drop created_at if we're passing it in...
            _drop_protected_attrs(models.Cluster, values)
            # NOTE(iccha-sethi): updated_at must be explicitly set in case
            #                   only ImageProperty table was modifited
            values['updated_at'] = timeutils.utcnow()

        if cluster_id:

            for cluster in session.query(models.Cluster).filter_by(
                    deleted=False).all():
                if cluster['id'] == cluster_id:
                    continue
                if cluster['name'] == values.get('name', None):
                    msg = "cluster name is repeated!"
                    LOG.debug(msg)
                    raise exception.Invalid(msg)
            if 'nodes' in values:
                delete_cluster_host(context, cluster_id, session)
                for host_id in eval(values['nodes']):
                    cluster_host_ref = models.ClusterHost()
                    hosts_values['cluster_id'] = project_ref.id
                    hosts_values['host_id'] = host_id
                    _update_values(cluster_host_ref, hosts_values)
                    cluster_host_ref.save(session=session)

            update_cluster_network(values, session, project_ref,
                                   interfaces_values, context, cluster_id)

            # update ----------------------------------------------------------

            query = session.query(models.Cluster).filter_by(id=cluster_id)

            # Validate fields for projects table.
            # This is similar to what is done
            # for the query result update except that we need to do it prior
            # in this case.
            # TODO(dosaboy): replace this with a dict comprehension once py26
            #                support is deprecated.
            keys = values.keys()
            refer_keys = copy.copy(list(keys))
            for k in refer_keys:
                if k not in project_ref.to_dict():
                    del values[k]
            updated = query.update(values, synchronize_session='fetch')

            if not updated:
                msg = (_('update cluster_id %(cluster_id)s failed') %
                       {'cluster_id': cluster_id})
                raise exception.Conflict(msg)

            project_ref = _cluster_get(context, cluster_id, session=session)
        else:
            all_clusters = session.query(models.Cluster).filter_by(
                deleted=False).all()
            for cluster in all_clusters:
                if cluster['name'] == values['name']:
                    msg = "cluster name is repeated!"
                    LOG.debug(msg)
                    raise exception.Forbidden(msg)
            project_ref.update(values)
            _update_values(project_ref, values)
            try:
                project_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("cluster ID %s already exists!"
                                          % values['id'])
            if 'nodes' in values:
                for host_id in eval(values['nodes']):
                    cluster_host_ref = models.ClusterHost()
                    hosts_values['cluster_id'] = project_ref.id
                    hosts_values['host_id'] = host_id
                    _update_values(cluster_host_ref, hosts_values)
                    cluster_host_ref.save(session=session)

            update_default_network(values, session, project_ref,
                                   interfaces_values, context)
            # add ------------------------------------------------------------
            save_service_role_ref(values, session, project_ref)
    return _cluster_get(context, project_ref.id)


def save_service_role_ref(values, session, project_ref):
    if values['type'] == 'TECS' or values['type'] is None:
        target_systems = ["os", "tecs"]
    else:
        target_systems = []
    role_query = []
    for target_system in target_systems:
        role_query = role_query + \
            session.query(models.Role).filter_by(
                type="template", cluster_id=None,
                deployment_backend=target_system).filter_by(
                deleted=False).all()
    for sub_role_query in role_query:
        role_ref = models.Role()
        role_ref.cluster_id = project_ref.id
        role_ref.name = sub_role_query.name
        role_ref.description = sub_role_query.description
        role_ref.status = sub_role_query.status
        role_ref.type = "default"
        role_ref.deployment_backend = sub_role_query.deployment_backend
        role_ref.role_type = sub_role_query.role_type
        role_ref.docker_vg_size = sub_role_query.docker_vg_size
        role_ref.optional = sub_role_query.optional
        role_ref.instance = '0'
        configset_ref = models.ConfigSet()
        configset_ref.name = project_ref.name + role_ref.name
        configset_ref.description = project_ref.name + role_ref.name
        configset_ref.save(session=session)
        role_ref.config_set_id = configset_ref.id
        role_ref.save(session=session)
        service_role_query = \
            session.query(models.ServiceRole).filter_by(
                role_id=sub_role_query.id).filter_by(
                deleted=False).all()
        for sub_service_role_query in service_role_query:
            service_role_ref = models.ServiceRole()
            service_role_ref.role_id = role_ref.id
            service_role_ref.service_id = \
                sub_service_role_query.service_id
            service_role_ref.save(session=session)


def update_default_network(values, session, project_ref,
                           interfaces_values, context):
    save_cluster_network_ref(values, session, project_ref,
                             interfaces_values, context)

    default_networks = get_default_networks(context, values)
    useable_type = ['default', 'custom', 'system']
    networks_query = \
        session.query(models.Network).filter(models.Network.type.in_(
            useable_type)).filter_by(deleted=False).all()
    # network and cluster split, when config ceph cluster,
    # should update cluster_networks tables before remove
    # network form default_networks
    ceph_need_networks_type = ["MANAGEMENT", "STORAGE_DATA", "TECSClient"]
    for network in networks_query:
        if network.network_type in default_networks:
            if values['type'] == "CloveStorage" and \
                    network.network_type in \
                    ceph_need_networks_type:
                # ceph support dual stack for TECSClient,
                # MANAGEMENT not support dual stack
                if (network.network_type == 'MANAGEMENT'
                        and not network.is_default_stack):
                    continue
                tecs_cluster_id = get_tecs_cluster_id(session)
                net_cluster_ids = get_network_clusters_id(context,
                                                          network.id,
                                                          session)
                # only copy networks from TECS cluster
                if tecs_cluster_id not in net_cluster_ids:
                    continue
                cluster_networks = \
                    get_cluster_network(context,
                                        project_ref.id,
                                        session)
                if network.id not in cluster_networks:
                    networks_values = {}
                    networks_values['cluster_id'] = project_ref.id
                    networks_values['network_id'] = network.id
                    cluster_network_ref = models.ClusterNetwork()
                    _update_values(cluster_network_ref, networks_values)
                    cluster_network_ref.save(session=session)
    for network in networks_query:
        if network.network_type in default_networks:
            default_networks.remove(network.network_type)

    if default_networks:
        LOG.info("Create networks %s for cluster %s" %
                 (default_networks, values.get('name')))
        network_query = \
            session.query(models.Network).filter_by(
                type="template").filter_by(deleted=False).all()
        for sub_network_query in network_query:
            if sub_network_query.network_type not in default_networks:
                continue
            network_ref = models.Network()
            network_ref.cluster_id = project_ref.id
            network_ref.name = sub_network_query.name
            network_ref.description = sub_network_query.description
            network_ref.network_type = sub_network_query.network_type
            network_ref.ml2_type = sub_network_query.ml2_type
            network_ref.capability = sub_network_query.capability
            network_ref.segmentation_type = \
                sub_network_query.segmentation_type
            network_ref.save(session=session)

            net_querys = session.query(models.Network).filter_by(
                name=sub_network_query.name).filter_by(deleted=False).all()
            cluster_networks = get_cluster_network(context, project_ref.id)
            for net_ref in net_querys:
                if net_ref.type == 'template':
                    continue
                if net_ref.id not in cluster_networks:
                    networks_values = {}
                    cluster_network_ref = models.ClusterNetwork()
                    networks_values['cluster_id'] = project_ref.id
                    networks_values['network_id'] = net_ref.id
                    _update_values(cluster_network_ref, networks_values)
                    cluster_network_ref.save(session=session)

            ip_ranges_query = \
                session.query(models.IpRange).filter_by(
                    network_id=sub_network_query.id).filter_by(
                    deleted=False).all()
            for ip_range in ip_ranges_query:
                ip_ranges_ref = models.IpRange()
                ip_ranges_ref.start = ip_range.start
                ip_ranges_ref.end = ip_range.end
                ip_ranges_ref.cidr = ip_range.cidr
                ip_ranges_ref.gateway = ip_range.gateway
                ip_ranges_ref.network_id = network_ref.id
                ip_ranges_ref.save(session=session)

    # add -------------------------------------------------------------
    # deal logic_network infos
    if 'logic_networks' in values:
        # insert data to logic_network tables
        logic_networks = eval(values['logic_networks'])
        if logic_networks:
            _cluster_add_logic_network(
                logic_networks=logic_networks,
                cluster_id=project_ref.id,
                session=session,
                status="add")

    # deal routers
    if 'routers' in values:
        routers = eval(values['routers'])
        if routers:
            _cluster_add_routers(
                routers=routers,
                cluster_id=project_ref.id,
                session=session,
                status="add"
            )


def update_cluster_network(values, session, project_ref, interfaces_values,
                           context, cluster_id):
    save_cluster_network_ref(values, session, project_ref,
                             interfaces_values, context)

    # update ----------------------------------------------------------
    # deal with logic_network
    if 'logic_networks' in values:
        query = session.query(models.Cluster).filter_by(id=cluster_id)
        if not query:
            raise exception.NotFound(
                "Cluster not found,id=%s" % cluster_id)
            # insert data to logic_network tables

        logic_networks = eval(values['logic_networks'])
        if logic_networks:
            _cluster_add_logic_network(
                logic_networks=logic_networks,
                cluster_id=project_ref.id,
                session=session,
                status="update")
        # ---start--delete all logic_networks
        # if values['logic_networks'] == []---
        else:
            logic_networks_query = session.query(models.LogicNetwork).\
                filter_by(cluster_id=cluster_id, deleted=False)
            if logic_networks_query:
                logic_networks_query.update(
                    {"deleted": True, "deleted_at": timeutils.utcnow()}
                )
        # ------------------------end---------------------------------------

    # deal routers
    if 'routers' in values:
        routers = eval(values['routers'])
        if routers:
            _cluster_add_routers(
                routers=routers,
                cluster_id=project_ref.id,
                session=session,
                status="update"
            )
        # ----delete all routers if values['routers'] == []---
        else:
            router_ref = \
                session.query(models.Router).filter_by(
                    cluster_id=cluster_id, deleted=False)
            if router_ref:
                router_ref.update(
                    {"deleted": True, "deleted_at": timeutils.utcnow()}
                )


def save_cluster_network_ref(values, session, project_ref, interfaces_values,
                             context):
    if 'networks' in values:
        # update cluster_networks table
        for interface_id in eval(values['networks']):
            query = \
                session.query(models.Network).filter_by(
                    id=interface_id)

            interfaces_values['cluster_id'] = project_ref.id
            interfaces_values['updated_at'] = timeutils.utcnow()
            updated = query.update(interfaces_values,
                                   synchronize_session='fetch')
            LOG.info(updated)
            cluster_networks = get_cluster_network(context, project_ref.id)
            if interface_id not in cluster_networks:
                networks_values = {}
                cluster_network_ref = models.ClusterNetwork()
                networks_values['cluster_id'] = project_ref.id
                networks_values['network_id'] = interface_id
                _update_values(cluster_network_ref, networks_values)
                cluster_network_ref.save(session=session)
        # ------------------------end--------------------------------


def save_cluster_host_info(values, context, session):
    if 'nodes' in values:
        for host_id in eval(values['nodes']):
            host = host_get(context, host_id, session=None,
                            force_show_deleted=False)
            host.status = "in-cluster"
            host.save(session=session)


def parse_range_params(values):
    if 'networking_parameters' in values:
        network_params = eval(values['networking_parameters'])
        if network_params:
            if 'gre_id_range' in network_params and \
               len(network_params['gre_id_range']) > 1:
                values['gre_id_start'] = network_params['gre_id_range'][0]
                values['gre_id_end'] = network_params['gre_id_range'][1]
            if 'vlan_range' in network_params and \
               len(network_params['vlan_range']) > 1:
                values['vlan_start'] = network_params['vlan_range'][0]
                values['vlan_end'] = network_params['vlan_range'][1]
            if 'vni_range' in network_params and \
               len(network_params['vni_range']) > 1:
                values['vni_start'] = network_params['vni_range'][0]
                values['vni_end'] = network_params['vni_range'][1]
            if 'net_l23_provider' in network_params:
                values['net_l23_provider'] = \
                    network_params.get('net_l23_provider', None)
            if 'base_mac' in network_params:
                values['base_mac'] = network_params.get('base_mac', None)
            if 'segmentation_type' in network_params:
                values['segmentation_type'] = \
                    network_params.get('segmentation_type', None)
            if 'public_vip' in network_params:
                values['public_vip'] = \
                    network_params.get('public_vip', None)


@retry
def _cluster_add_routers(**params):
    session = params['session'] or get_session()
    if 0 == cmp(params['status'], "update"):
        router_ref = \
            session.query(models.Router).filter_by(
                cluster_id=params['cluster_id'])
        if router_ref.all():
            router_ref.update(
                {"deleted": True, "deleted_at": timeutils.utcnow()}
            )

    logic_networks_query_all = []
    logic_networks_query = session.query(models.LogicNetwork). \
        filter_by(cluster_id=params['cluster_id'], deleted=False)
    if logic_networks_query:
        logic_networks_query_all = logic_networks_query.all()

    for router in params['routers']:
        # inser data to router tables
        router_values = {}
        router_ref = models.Router()
        router_values['name'] = router.get('name', None)
        router_values['description'] = router.get('description', None)
        router_values['cluster_id'] = params['cluster_id']
        external_name = router.get('external_logic_network', None)
        if external_name:
            logic_network_query = \
                session.query(models.LogicNetwork).filter_by(
                    name=external_name).filter_by(deleted=False).first()
            if logic_network_query:
                router_values['external_logic_network'] = external_name

        _update_values(router_ref, router_values)
        router_ref.save(session)
        # submit logic_network info to affair

        for internal_subnet_name in router.get('subnets', None):
            for logic_netwrok in logic_networks_query_all:
                subnet_query = \
                    session.query(models.Subnet).filter_by(
                        name=internal_subnet_name,
                        deleted=False,
                        logic_network_id=logic_netwrok.id)
                if subnet_query.first():
                    subnet_query.update(
                        {"router_id": router_ref.id,
                         "updated_at": timeutils.utcnow()}
                    )


@retry
def _cluster_add_logic_network(**params):
    session = params['session'] or get_session()
    logic_networks_query_all = []
    if "update" == params['status']:
        logic_networks_query = session.query(models.LogicNetwork).\
            filter_by(cluster_id=params['cluster_id'], deleted=False)
        if logic_networks_query:
            logic_networks_query_all = logic_networks_query.all()
            logic_networks_query.update(
                {"deleted": True, "deleted_at": timeutils.utcnow()}
            )

    for logic_network in params['logic_networks']:
        # insert data to subnet table
        logic_network_values = {}
        logic_network_values['name'] = logic_network.get('name', None)
        logic_network_values['type'] = logic_network.get('type', None)
        logic_network_values['segmentation_type'] = \
            logic_network.get('segmentation_type', None)
        logic_network_values['segmentation_id'] = \
            logic_network.get('segmentation_id', None)
        if logic_network.get('shared', None):
            logic_network_values['shared'] = True
        if logic_network.get('physnet_name', None):
            query_list = session.query(models.Network).\
                filter_by(cluster_id=params['cluster_id']).filter_by(
                    deleted=False).all()
            if (query_list and [valid_physnet
                                for valid_physnet in query_list
                                if logic_network['physnet_name'] ==
                                valid_physnet.name]) or \
                    logic_network.get('segmentation_type', None) == "flat":
                logic_network_values['physnet_name'] = \
                    logic_network['physnet_name']
        logic_network_values['cluster_id'] = params['cluster_id']

        logic_network_ref = models.LogicNetwork()
        _update_values(logic_network_ref, logic_network_values)
        logic_network_ref.save(session)
        # submit logic_network info to affair

        if logic_network.get('subnets', None):
            _cluster_add_subnet(
                subnets=logic_network['subnets'],
                logic_networks_query_all=logic_networks_query_all,
                logic_network_id=logic_network_ref.id,
                session=session,
                status=params['status'])


@retry
def _cluster_add_subnet(**params):
    session = params['session'] or get_session()
    subnets_query_all = []
    if "update" == params['status']:
        for logic_network_query in params['logic_networks_query_all']:
            subnet_query = session.query(models.Subnet).\
                filter_by(logic_network_id=logic_network_query.id,
                          deleted=False)
            if subnet_query:
                subnets_query_all += subnet_query.all()
                subnet_query.update({
                    "deleted": True, "deleted_at": timeutils.utcnow()}
                )

    for subnet in params['subnets']:
        subnet_values = {}
        subnet_values['cidr'] = subnet.get('cidr', None)
        subnet_values['gateway'] = subnet.get('gateway', None)
        subnet_values['name'] = subnet.get('name', None)
        subnet_values['logic_network_id'] = params['logic_network_id']

        subnet_ref = models.Subnet()
        _update_values(subnet_ref, subnet_values)
        subnet_ref.save(session)

        if subnet.get('floating_ranges', None):
            _cluster_add_floating_range(
                values=subnet['floating_ranges'],
                subnets_query_all=subnets_query_all,
                subnet_id=subnet_ref.id,
                session=session,
                status=params['status'])

        if subnet.get('dns_nameservers', None):
            _cluster_add_dns_nameservers(
                values=subnet['dns_nameservers'],
                subnets_query_all=subnets_query_all,
                subnet_id=subnet_ref.id,
                session=session,
                status=params['status'])


@retry
def _cluster_add_floating_range(**params):
    session = params['session'] or get_session()
    floating_range_values = dict()
    if params['status'] == "update":
        for subnet_query in params['subnets_query_all']:
            query = session.query(models.FloatIpRange).\
                filter_by(subnet_id=subnet_query.id).filter_by(deleted=False)
            if query.first() is not None:
                floating_range_values['updated_at'] = timeutils.utcnow()
                query.delete(synchronize_session='fetch')

    if params['values']:
        for floating_range in params['values']:
            float_ip_range_ref = models.FloatIpRange()
            if len(floating_range) > 1:
                floating_range_values['start'] = floating_range[0]
                floating_range_values['end'] = floating_range[1]
            floating_range_values['subnet_id'] = params['subnet_id']
            float_ip_range_ref.update(floating_range_values)
            _update_values(float_ip_range_ref, floating_range_values)
            float_ip_range_ref.save(session=session)


@retry
def _cluster_add_dns_nameservers(**params):
    session = params['session'] or get_session()
    dns_nameservers_values = dict()
    if params['status'] == "update":
        for subnet_query in params['subnets_query_all']:
            query = session.query(models.DnsNameservers).\
                filter_by(subnet_id=subnet_query.id).filter_by(deleted=False)
            if query.first() is not None:
                dns_nameservers_values['updated_at'] = timeutils.utcnow()
                query.delete(synchronize_session='fetch')

    if params['values']:
        for dns_nameservers in params['values']:
            dns_Nameservers_ref = models.DnsNameservers()
            dns_nameservers_values['dns'] = dns_nameservers
            dns_nameservers_values['subnet_id'] = params['subnet_id']
            session.query(models.DnsNameservers).filter_by(
                subnet_id=params['subnet_id']).filter_by(deleted=False)
            dns_Nameservers_ref.update(dns_nameservers_values)
            _update_values(dns_Nameservers_ref, dns_nameservers_values)
            dns_Nameservers_ref.save(session=session)


def _check_component_id(component_id):
    """
    check if the given component id is valid before executing operations. For
    now, we only check its length. The original purpose of this method is
    wrapping the different behaviors between
    MySql and DB2 when the component id
    length is longer than the defined length in database model.
    :param component_id: The id of the component we want to check
    :return: Raise NoFound exception if given component id is invalid
    """
    if (component_id and
        len(component_id) >
            models.Component.id.property.columns[0].type.length):
        raise exception.NotFound()


@retry
@utils.no_4byte_params
def _component_update(context, values, component_id):
    """
    Used internally by component_add and component_update

    :param context: Request context
    :param values: A dict of attributes to set
    :param component_id: If None, create the component,
    otherwise, find and update it
    """

    # NOTE(jbresnah) values is altered in this so a copy is needed
    values = values.copy()

    session = get_session()
    with session.begin():
        if component_id:
            component_ref = _component_get(context, component_id,
                                           session=session)
        else:
            component_ref = models.Component()
            # if host_ref.id is None:
            #    host_ref.id = str(uuid.uuid4())
        if component_id:
            # Don't drop created_at if we're passing it in...
            _drop_protected_attrs(models.Component, values)
            # NOTE(iccha-sethi): updated_at must be explicitly set in case
            #                   only ImageProperty table was modifited
            values['updated_at'] = timeutils.utcnow()

        if component_id:
            query = session.query(models.Component).filter_by(
                id=component_id).filter_by(deleted=False)

            # Validate fields for components table.
            # This is similar to what is done
            # for the query result update except that we need to do it prior
            # in this case.
            # TODO(dosaboy): replace this with a dict comprehension once py26
            #                support is deprecated.
            keys = values.keys()
            for k in keys:
                if k not in component_ref.to_dict():
                    del values[k]
            updated = query.update(values, synchronize_session='fetch')

            if not updated:
                msg = (_('update component_id %(component_id)s failed') %
                       {'component_id': component_id})
                raise exception.Conflict(msg)

            component_ref = _component_get(context, component_id,
                                           session=session)
        else:
            # print "1 host_ref.id:%s" % host_ref.id
            # print host_ref.created_at
            # print values
            # values["id"] = host_ref.id
            component_ref.update(values)
            # Validate the attributes before we go any further. From my
            # investigation, the @validates decorator does not validate
            # on new records, only on existing records, which is, well,
            # idiotic.
            _update_values(component_ref, values)
            # print "2 host_ref.id:%s" % host_ref.id
            # print host_ref.created_at
            # print values
            try:
                component_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("component ID %s already exists!"
                                          % values['id'])

    return component_get(context, component_ref.id)


def component_update(context, component_id, values):
    """
    Set the given properties on an component and update it.

    :raises NotFound if component does not exist.
    """
    return _component_update(context, values, component_id)


@retry
def _cluster_get(context, cluster_id, session=None, force_show_deleted=False):
    """Get an project or raise if it does not exist."""
    _check_cluster_id(cluster_id)
    session = session or get_session()

    try:
        query = session.query(models.Cluster).filter_by(
            id=cluster_id).filter_by(
            deleted=False)
        # filter out deleted items if context disallows it
        if not force_show_deleted:
            query = query.filter_by(deleted=False)

        project = query.one()

    except sa_orm.exc.NoResultFound as e:
        msg = "No cluster found with ID %s, err: %s" % (cluster_id, e)
        LOG.exception(msg)
        raise exception.NotFound(msg)

    return project


@retry
def get_logic_network(context, cluster_id, session=None,
                      force_show_deleted=False):
    """Get an logic network or raise if it does not exist."""
    session = session or get_session()
    try:
        query = session.query(models.LogicNetwork).filter_by(
            cluster_id=cluster_id).filter_by(deleted=False)

        logic_networks = query.all()

    except sa_orm.exc.NoResultFound:
        msg = "No logic network found with cluster ID %s" % cluster_id
        LOG.debug(msg)
        raise exception.NotFound(msg)
    for logic_network in list(logic_networks):
        # subnet_list = []
        subnet = _get_subnet(context, logic_network['id'], None, session)
        # subnet_list.append(subnet)
        logic_network['subnets'] = subnet

    return logic_networks


def logic_network_get_all(context, cluster_id=None, filter=None,
                          force_show_deleted=False):
    """Get an logic network or raise if it does not exist."""
    return _logic_network_get_all(context, cluster_id=cluster_id,
                                  filter=filter,
                                  force_show_deleted=force_show_deleted)


@retry
def _logic_network_get_all(context, cluster_id,
                           filter=None, force_show_deleted=False):
    """Get an logic network or raise if it does not exist."""
    session = get_session()
    try:
        if filter:
            filter.update({'deleted': False})
        else:
            filter = {'deleted': False}
        if cluster_id:
            filter.update({'cluster_id': cluster_id})
        query = session.query(models.LogicNetwork).filter_by(
            **filter)
        logic_networks_meta = query.all()
        if not logic_networks_meta:
            return []
        logic_networks = []
        for item in logic_networks_meta:
            network_dict = item.to_dict()
            ip_ranges = get_network_ip_range(context, item.id)
            ip_range_list = config_ip_ranges(ip_ranges)
            network_dict['ip_ranges'] = ip_range_list
            logic_networks.append(network_dict)
        return logic_networks
    except Exception as e:
        LOG.exception(str(e))
        raise


@retry
def update_logic_network(context, meta):
    session = get_session()
    filter = {'deleted': False}
    values = copy.deepcopy(meta)
    if values.get('id'):
        filter['id'] = values['id']
    elif values.get('name'):
        filter.update({'name': values['name']})
    else:
        msg = "id or name must be given when update logic_network,"\
              " error data: %s" % values
        LOG.error(msg)
        raise exception.Invalid(msg)
    ip_ranges_values = dict()
    ip_ranges_values['start'] = values.get('ip_range', ['', ''])[0]
    ip_ranges_values['end'] = values.get('ip_range', ['', ''])[1]
    ip_ranges_values['cidr'] = values.get('cidr', '')
    ip_ranges_values['vlan_id'] = values.get('vlan', '')
    ip_ranges_values['gateway'] = values.get('gateway', '')
    ip_ranges_values['used_ips'] = values.get('used_ips', '[]')
    ip_ranges = []
    if values.get('ip_ranges'):
        ip_ranges = values['ip_ranges']

    query = session.query(models.LogicNetwork).filter_by(**filter).\
        filter_by(deleted=False)
    if query.all() != []:
        logic_network_id = query.all()[0].id
        logic_network_ref = _logic_network_get(context, logic_network_id,
                                               session=session)[0]
        keys = values.keys()
        refer_keys = copy.copy(list(keys))
        for k in refer_keys:
            if k not in logic_network_ref.to_dict():
                del values[k]
        updated = query.update(values, synchronize_session='fetch')
        if not updated:
            msg = (_('update logic_network_id %(logic_network_id)s failed') %
                   {'logic_network_id': logic_network_id})
            raise exception.Conflict(msg)
    else:
        logic_network_ref = models.LogicNetwork()
        logic_network_ref.update(values)
        _update_values(logic_network_ref, values)
        logic_network_ref.save(session=session)

    ip_ranges_values['network_id'] = logic_network_ref.id
    delete_network_ip_range(context, ip_ranges_values['network_id'])
    try:
        if ip_ranges:
            for ip_range_value in ip_ranges:
                ip_range_value['network_id'] = logic_network_ref.id
                ip_range_ref = models.IpRange()
                ip_range_ref.update(ip_range_value)
                _update_values(ip_range_ref, ip_range_value)
                ip_range_ref.save(session=session)
        else:
            ip_range_ref = models.IpRange()
            ip_range_ref.update(ip_ranges_values)
            _update_values(ip_range_ref, ip_ranges_values)
            ip_range_ref.save(session=session)
    except db_exception.DBDuplicateEntry:
        if ip_ranges:
            raise exception.Duplicate(
                "update ip range %s failed!" % ip_ranges)
        else:
            raise exception.Duplicate(
                "update ip range %s failed!" % values['ip_range'])
    return _logic_network_get(context, logic_network_ref.id,
                              session=session)[0]


@retry
def _logic_network_get(context, id=None, name=None,
                       session=None, force_show_deleted=False):
    filter = {'deleted': force_show_deleted}
    if id:
        filter['id'] = id
    if name:
        filter['name'] = name
    session = session or get_session()
    try:
        query = session.query(models.LogicNetwork).filter_by(**filter)
        logic_networks = query.all()
    except sa_orm.exc.NoResultFound:
        msg = "No logic network found with id=%s, and name=%s"\
            % (id, name)
        LOG.error(msg)
        raise exception.NotFound(msg)
    return logic_networks


@retry
@utils.no_4byte_params
def delete_logic_network(context, id=None, name=None):
    session = get_session()
    network_id = id
    logic_networks = _logic_network_get(context, network_id, name)
    with session.begin():
        for logic_network in logic_networks:
            net_id = logic_network.id
            delete_network_ip_range(context, net_id, session=session)
            logic_network.delete(session=session)


@retry
def _get_subnet(context, logic_network_id=None, router_id=None,
                session=None, force_show_deleted=False):
    """Get an subnet or raise if it does not exist."""
    session = session or get_session()
    try:
        if logic_network_id and router_id is None:
            query = \
                session.query(models.Subnet).filter_by(
                    logic_network_id=logic_network_id).filter_by(
                    deleted=False)
        elif logic_network_id is None and router_id is not None:
            query = session.query(models.Subnet).filter_by(router_id=router_id)
            query = query.filter_by(deleted=False)
            return query.all()
        else:
            query = session.query(models.Subnet)

        if not force_show_deleted:
            query = query.filter_by(deleted=False)

        subnets = query.all()

    except sa_orm.exc.NoResultFound:
        msg = ("No Float Ip Range found with "
               "logic_network_id %s and router_id  %s"
               % (logic_network_id, router_id))
        LOG.debug(msg)
        raise exception.NotFound(msg)

    def ip_into_int(ip): return reduce(lambda x, y: (x << 8) + y,
                                       map(int, ip.split('.')))

    def int_to_ip(x): return '.'.join(
        [str(x / (256 ** i) % 256) for i in range(3, -1, -1)])
    for subnet in subnets:
        dns_nameservers = _dns_nameservers_get(context, subnet['id'], session)
        subnet['dns_nameservers'] = \
            [dns_server['dns'] for dns_server in
                dns_nameservers] if dns_nameservers else []
        subnet['dns_nameservers'].sort()

        float_ip_range = _float_ip_range_get(context, subnet['id'], session)
        if float_ip_range and len(float_ip_range) > 1:
            int_ip_range = \
                [[ip_into_int(float_ip[0]), ip_into_int(float_ip[1])] for
                    float_ip in float_ip_range]
            int_ip_range = sorted(int_ip_range, key=lambda x: x[0])
            float_ip_range = \
                [[int_to_ip(int_ip[0]), int_to_ip(int_ip[1])] for
                    int_ip in int_ip_range]
        subnet['floating_ranges'] = float_ip_range if float_ip_range else []

    return subnets


@retry
def _float_ip_range_get(context, subnet_id, session=None,
                        force_show_deleted=False):
    """Get an project or raise if it does not exist."""
    session = session or get_session()

    try:
        query = \
            session.query(models.FloatIpRange).filter_by(
                subnet_id=subnet_id).filter_by(deleted=False)
        # filter out deleted items if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)

        floatIpRange = query.all()

        float_ip_ranges_list = []
        for float_ip_range in list(floatIpRange):
            float_ip_range_list = []
            float_ip_range_list.append(float_ip_range.start)
            float_ip_range_list.append(float_ip_range.end)
            float_ip_ranges_list.append(float_ip_range_list)

    except sa_orm.exc.NoResultFound:
        msg = "float ip range no found with subnet ID %s" % subnet_id
        LOG.debug(msg)
        raise exception.NotFound(msg)

    return float_ip_ranges_list


@retry
def _dns_nameservers_get(context, subnet_id, session=None,
                         force_show_deleted=False):
    """Get an nameservers or raise if it does not exist."""
    session = session or get_session()

    try:
        query = session.query(models.DnsNameservers).filter_by(
            subnet_id=subnet_id).filter_by(deleted=False)
        # filter out deleted items if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)

        dns_nameservers = query.all()

    except sa_orm.exc.NoResultFound:
        msg = "No dns nameservers found with subnet ID %s" % subnet_id
        LOG.debug(msg)
        raise exception.NotFound(msg)

    return dns_nameservers


@retry
def router_get(context, cluster_id, session=None,
               force_show_deleted=False):
    """Get an routers or raise if it does not exist."""
    session = session or get_session()
    try:
        query = session.query(models.Router).filter_by(
            cluster_id=cluster_id).filter_by(deleted=False)
        if not force_show_deleted:
            query = query.filter_by(deleted=False)

        routers = query.all()
        routers_list = []
        for router in routers:
            subnets = []
            router_id = router['id']
            subnets = _get_subnet(context, None, router_id, session)
            router['subnets'] = [subnet.name for subnet in subnets]
            routers_list.append(router)

    except sa_orm.exc.NoResultFound:
        msg = "No routers found with cluster ID %s" % cluster_id
        LOG.debug(msg)
        raise exception.NotFound(msg)

    return routers_list


def cluster_get(context, cluster_id, session=None,
                force_show_deleted=False):
    try:
        cluster = _cluster_get(context, cluster_id, session=session,
                               force_show_deleted=force_show_deleted)
    except Exception as e:
        msg = "No cluster found with ID %s, err: %s" % (cluster_id, e)
        LOG.exception(msg)
        raise exception.NotFound(msg)
    return cluster


def cluster_add(context, values):
    """Add an cluster from the values dictionary."""
    return _cluster_update(context, values, None)


def cluster_update(context, cluster_id, values):
    """
    Set the given properties on an cluster and update it.

    :raises NotFound if cluster does not exist.
    """
    return _cluster_update(context, values, cluster_id)


@retry
def get_cluster_host(context, cluster_id, session=None,
                     force_show_deleted=False):
    _check_cluster_id(cluster_id)
    session = session or get_session()
    try:
        query = session.query(models.ClusterHost).filter_by(
            cluster_id=cluster_id, deleted=False)
        # filter out deleted items if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)

        cluster_hosts = query.all()
        cluster_hosts_id = [item.host_id for item in cluster_hosts]

    except sa_orm.exc.NoResultFound:
        msg = "No cluster found with ID %s" % cluster_id
        LOG.debug(msg)
        raise exception.NotFound(msg)

    return cluster_hosts_id


@retry
def get_host_cluster(context, host_id, session=None,
                     force_show_deleted=False):
    _check_host_id(host_id)
    session = session or get_session()
    try:
        query = session.query(models.ClusterHost).filter_by(
            host_id=host_id, deleted=False)
        # filter out deleted items if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)
        host_clusters_ref = query.all()
        host_clusters = []
        for host_cluster in host_clusters_ref:
            cluster_meta = session.query(models.Cluster).filter_by(deleted=False).\
                filter_by(id=host_cluster.cluster_id).first().to_dict()
            host_clusters.append(cluster_meta)

    except sa_orm.exc.NoResultFound:
        msg = "No cluster found with ID %s" % host_id
        LOG.debug(msg)
        raise exception.NotFound(msg)

    return host_clusters


@retry
def get_cluster_network_info(context, cluster_id, session=None,
                             force_show_deleted=False):
    _check_cluster_id(cluster_id)
    session = session or get_session()
    try:
        filters = {'cluster_id': cluster_id, 'deleted': False}
        query = session.query(models.ClusterNetwork).filter_by(
            **filters)
        # filter out deleted items if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)

        cluster_networks = query.all()
    except sa_orm.exc.NoResultFound:
        msg = "No networks found with cluster ID %s" % cluster_id
        LOG.debug(msg)
        raise exception.NotFound(msg)
    return cluster_networks


def get_cluster_network(context, cluster_id, session=None,
                        force_show_deleted=False):
    cluster_networks = get_cluster_network_info(
        context, cluster_id,  session=session,
        force_show_deleted=force_show_deleted)
    cluster_networks_id = [item.network_id for item in cluster_networks]

    return cluster_networks_id


@retry
def get_network_cluster(context, network_id, session=None,
                        force_show_deleted=False):
    _check_network_id(network_id)
    session = session or get_session()
    try:
        query = session.query(models.ClusterNetwork).filter_by(
            network_id=network_id, deleted=False)
        # filter out deleted items if context disallows it
        if not force_show_deleted:
            query = query.filter_by(deleted=False)
        network_clusters_ref = query.all()
        network_clusters = []
        for network_cluster in network_clusters_ref:
            cluster_meta = \
                session.query(models.Cluster).filter_by(deleted=False). \
                filter_by(id=network_cluster.cluster_id).first().to_dict()
            network_clusters.append(cluster_meta)

    except sa_orm.exc.NoResultFound:
        msg = "No cluster found with network ID %s" % network_id
        LOG.debug(msg)
        raise exception.NotFound(msg)

    return network_clusters


@retry
def get_network_clusters_id(context, network_id, session=None,
                            force_show_deleted=False):
    _check_network_id(network_id)
    session = session or get_session()
    try:
        query = session.query(models.ClusterNetwork).filter_by(
            network_id=network_id, deleted=False)
        # filter out deleted items if context disallows it
        if not force_show_deleted:
            query = query.filter_by(deleted=False)

        network_clusters = query.all()
        network_clusters_id = [item.cluster_id for item in network_clusters]
        return network_clusters_id
    except sa_orm.exc.NoResultFound:
        msg = "No cluster found with network ID %s" % network_id
        LOG.debug(msg)
        raise exception.NotFound(msg)


@retry
def _component_get(context, component_id, session=None,
                   force_show_deleted=False):
    """Get an component or raise if it does not exist."""
    _check_component_id(component_id)
    session = session or get_session()

    try:
        query = session.query(models.Component).filter_by(
            id=component_id).filter_by(deleted=False)
        # filter out deleted items if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)

        component = query.one()

    except sa_orm.exc.NoResultFound:
        msg = "No component found with ID %s" % component_id
        LOG.debug(msg)
        raise exception.NotFound(msg)

    return component


def component_get(context, component_id, session=None,
                  force_show_deleted=False):
    component = _component_get(context, component_id, session=session,
                               force_show_deleted=force_show_deleted)
    return component


def component_add(context, values):
    """Add an component from the values dictionary."""
    return _component_update(context, values, None)


@retry
def _component_services_get(context, component_id, session=None):
    """Get an service or raise if it does not exist."""
    _check_component_id(component_id)
    session = session or get_session()
    try:
        query = session.query(models.Service).filter_by(
            component_id=component_id).filter_by(deleted=False)
        services = query.all()
    except sa_orm.exc.NoResultFound:
        msg = "No component found with ID %s" % component_id
        LOG.debug(msg)
        raise exception.NotFound(msg)
    return services


@retry
def _services_used_in_cluster(context, services_id, session=None):
    session = session or get_session()
    services_used = set()
    for service_id in services_id:
        _check_service_id(service_id)
        try:
            query = session.query(models.ServiceRole).filter_by(
                service_id=service_id).filter_by(deleted=False)
            service_roles = query.all()
            for service_role in service_roles:
                role_ref = _role_get(context, service_role.role_id,
                                     session=session)
                if role_ref.type != 'template':
                    services_used.add(service_id)
        except sa_orm.exc.NoResultFound:
            msg = "No service role found with ID %s" % service_id
            LOG.debug(msg)
            raise exception.NotFound(msg)
    return services_used


@retry
def component_destroy(context, component_id):
    """Destroy the component or raise if it does not exist."""
    session = get_session()

    services = _component_services_get(context, component_id, session)
    services_id = [service.id for service in services]

    services_used = _services_used_in_cluster(context, services_id, session)
    if services_used:
        msg = "Services '%s' of component '%s' is using in cluster" % (
              ','.join(services_used), component_id)
        raise exception.DeleteConstrainted(msg)

    for service_id in services_id:
        _service_destroy(context, service_id)

    with session.begin():
        component_ref = _component_get(context, component_id, session=session)
        component_ref.delete(session=session)

    return component_ref


def _check_service_id(service_id):
    """
    check if the given service id is valid before executing operations. For
    now, we only check its length. The original purpose of this method is
    wrapping the different behaviors between MySql and DB2 when the service id
    length is longer than the defined length in database model.
    :param service_id: The id of the service we want to check
    :return: Raise NoFound exception if given service id is invalid
    """
    if (service_id and
            len(service_id) > models.Service.id.property.columns[0].type.length):
        raise exception.NotFound()


@retry
@utils.no_4byte_params
def _service_update(context, values, service_id):
    """
    Used internally by service_add and service_update

    :param context: Request context
    :param values: A dict of attributes to set
    :param service_id: If None, create the service,
    otherwise, find and update it
    """

    # NOTE(jbresnah) values is altered in this so a copy is needed
    values = values.copy()

    session = get_session()
    with session.begin():
        if service_id:
            service_ref = _service_get(context, service_id, session=session)
        else:
            service_ref = models.Service()
            # if host_ref.id is None:
            #    host_ref.id = str(uuid.uuid4())
        if service_id:
            # Don't drop created_at if we're passing it in...
            _drop_protected_attrs(models.Service, values)
            # NOTE(iccha-sethi): updated_at must be explicitly set in case
            #                   only ImageProperty table was modifited
            values['updated_at'] = timeutils.utcnow()

        if service_id:
            query = session.query(models.Service).filter_by(
                id=service_id).filter_by(deleted=False)

            # Validate fields for services table.
            # This is similar to what is done
            # for the query result update except that we need to do it prior
            # in this case.
            # TODO(dosaboy): replace this with a dict comprehension once py26
            #                support is deprecated.
            keys = values.keys()
            for k in keys:
                if k not in service_ref.to_dict():
                    del values[k]
            updated = query.update(values, synchronize_session='fetch')

            if not updated:
                msg = (_('update service_id %(service_id)s failed') %
                       {'service_id': service_id})
                raise exception.Conflict(msg)

            service_ref = _service_get(context, service_id, session=session)
        else:
            # print "1 host_ref.id:%s" % host_ref.id
            # print host_ref.created_at
            # print values
            # values["id"] = host_ref.id
            service_ref.update(values)
            # Validate the attributes before we go any further. From my
            # investigation, the @validates decorator does not validate
            # on new records, only on existing records, which is, well,
            # idiotic.
            _update_values(service_ref, values)
            # print "2 host_ref.id:%s" % host_ref.id
            # print host_ref.created_at
            # print values
            try:
                service_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("service ID %s already exists!"
                                          % values['id'])

    return service_get(context, service_ref.id)


def service_update(context, service_id, values):
    """
    Set the given properties on an service and update it.

    :raises NotFound if service does not exist.
    """
    return _service_update(context, values, service_id)


@retry
def _service_get(context, service_id, session=None, force_show_deleted=False):
    """Get an service or raise if it does not exist."""
    _check_service_id(service_id)
    session = session or get_session()

    try:
        query = session.query(models.Service).filter_by(
            id=service_id).filter_by(deleted=False)
        # filter out deleted items if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)

        service = query.one()

    except sa_orm.exc.NoResultFound:
        msg = "No service found with ID %s" % service_id
        LOG.debug(msg)
        raise exception.NotFound(msg)

    return service


def service_get(context, service_id, session=None, force_show_deleted=False):
    service = _service_get(context, service_id, session=session,
                           force_show_deleted=force_show_deleted)
    return service


def service_add(context, values):
    """Add an service from the values dictionary."""
    return _service_update(context, values, None)


@retry
def _delete_service_role(context, service_id, session=None):
    _check_service_id(service_id)
    session = session or get_session()
    try:
        query = session.query(models.ServiceRole).filter_by(
            service_id=service_id).filter_by(deleted=False)
        service_roles = query.all()
        for service_role in service_roles:
            service_role.delete(session=session)
    except sa_orm.exc.NoResultFound:
        msg = "No service role found with ID %s" % service_id
        LOG.debug(msg)
        raise exception.NotFound(msg)


@retry
def _service_destroy(context, service_id):
    """Destroy the service or raise if it does not exist."""
    session = get_session()
    _delete_service_role(context, service_id, session)
    with session.begin():
        service_ref = _service_get(context, service_id, session=session)
        service_ref.delete(session=session)
    return service_ref


@retry
def service_destroy(context, service_id):
    """Destroy the service or raise if it does not exist."""
    session = get_session()

    services_used = _services_used_in_cluster(context, [service_id], session)
    if services_used:
        msg = "The service %s usd in cluster" % ','.join(services_used)
        raise exception.DeleteConstrainted(msg)

    return _service_destroy(context, service_id)


@retry
def service_get_all(context, filters=None, marker=None, limit=None,
                    sort_key=None, sort_dir=None):
    """
    Get all hosts that match zero or more filters.

    :param filters: dict of filter keys and values. If a 'properties'
                    key is present, it is treated as a dict of key/value
                    filters on the host properties attribute
    :param marker: host id after which to start page
    :param limit: maximum number of hosts to return
    :param sort_key: list of host attributes by which results should be sorted
    :param sort_dir: directions in which results should be sorted (asc, desc)
    """
    sort_key = ['created_at'] if not sort_key else sort_key

    default_sort_dir = 'desc'

    if not sort_dir:
        sort_dir = [default_sort_dir] * len(sort_key)
    elif len(sort_dir) == 1:
        default_sort_dir = sort_dir[0]
        sort_dir *= len(sort_key)

    filters = filters or {}

    showing_deleted = 'changes-since' in filters or filters.get('deleted',
                                                                False)
    marker_service = None
    if marker is not None:
        marker_service =\
            _service_get(context,
                         marker,
                         force_show_deleted=showing_deleted)

    for key in ['created_at', 'id']:
        if key not in sort_key:
            sort_key.append(key)
            sort_dir.append(default_sort_dir)

    session = get_session()

    query = session.query(models.Service).filter_by(deleted=showing_deleted)

    query = _paginate_query(query, models.Service, limit,
                            sort_key,
                            marker=marker_service,
                            sort_dir=None,
                            sort_dirs=sort_dir)

    services = []
    for service in query.all():
        service_dict = service.to_dict()
        services.append(service_dict)
    return services


@retry
def get_multi_hosts_roles(context, host_ids, session=None, groups_id=None):
    session = session or get_session()
    hosts_roles = []
    try:
        role_filter = [
            models.Role.deleted == undeleted_flag,
            models.GroupHost.deleted == undeleted_flag,
            models.GroupRole.deleted == undeleted_flag,
            models.Role.id == models.GroupRole.role_id,
            models.GroupHost.group_id == models.GroupRole.group_id,
            models.GroupHost.host_id.in_(host_ids)]
        if groups_id:
            role_filter.append(models.GroupRole.group_id.in_(groups_id))
        query = session.query(
            models.Role, models.GroupHost, models.GroupRole).\
            filter(sa_sql.and_(*role_filter))
        for item in query.all():
            hosts_roles.append({
                "host_id": item.GroupHost.host_id,
                "role_id": item.Role.id,
                "name": item.Role.name,
                "deployment_backend": item.Role.deployment_backend})
    except sa_orm.exc.NoResultFound:
        msg = "No role found with ID %s" % host_ids
        LOG.debug(msg)
        raise exception.NotFound(msg)

    return hosts_roles


@retry
def _role_host_member_get(context, session, role_id=None, host_id=None):
    """
    Fetch an HostRole entity by id.
    """

    if host_id is not None and role_id is not None:
        role_filter = [
            models.Role.deleted == undeleted_flag,
            models.GroupHost.deleted == undeleted_flag,
            models.GroupRole.deleted == undeleted_flag,
            models.Role.id == models.GroupRole.role_id,
            models.GroupHost.group_id == models.GroupRole.group_id,
            models.Role.id == role_id, models.GroupHost.host_id == host_id]
    elif role_id is not None and host_id is None:
        role_filter = [
            models.Role.deleted == undeleted_flag,
            models.GroupHost.deleted == undeleted_flag,
            models.GroupRole.deleted == undeleted_flag,
            models.Role.id == models.GroupRole.role_id,
            models.GroupHost.group_id == models.GroupRole.group_id,
            models.Role.id == role_id]
    elif host_id is not None and role_id is None:
        role_filter = [
            models.Role.deleted == undeleted_flag,
            models.GroupHost.deleted == undeleted_flag,
            models.GroupRole.deleted == undeleted_flag,
            models.Role.id == models.GroupRole.role_id,
            models.GroupHost.group_id == models.GroupRole.group_id,
            models.GroupHost.host_id == host_id]
    query = session.query(models.Role, models.GroupHost, models.GroupRole).\
        filter(sa_sql.and_(*role_filter))
    return query.all()


def role_host_member_get(context, member_id=None, host_id=None):
    session = get_session()
    nodes_ref = _role_host_member_get(context, session, member_id, host_id)
    return nodes_ref


@retry
def _set_host_status(context, host_id, status):
    session = get_session()
    host_ref = _host_get(context, host_id, session=session)
    host_ref.status = status
    host_ref.save(session=session)


@retry
def role_host_member_delete(context, role_id=None, host_id=None, session=None):
    """Delete an HostRole object."""
    if session:
        if role_id:
            group_roles_delete(context, None, role_id, session)
        if host_id:
            group_hosts_delete(context, None, host_id, session)
    else:
        session = get_session()
        with session.begin():
            if role_id:
                group_roles_delete(context, None, role_id)
            if host_id:
                group_hosts_delete(context, None, host_id, session)


def _role_service_member_get(context, session, member_id):
    """Fetch an ServiceRole entity by id."""
    query = session.query(models.ServiceRole)
    query = query.filter(models.ServiceRole.role_id == member_id).filter(
        models.ServiceRole.deleted == undeleted_flag)

    return query.all()


@retry
def role_service_member_delete(context, member_id, session=None):
    """Delete an ServiceRole object."""
    if session:
        services_ref = _role_service_member_get(context, session, member_id)
        for service_ref in services_ref:
            if service_ref.role_id == member_id:
                service_ref.update({'deleted': True})
    else:
        session = get_session()
        services_ref = _role_service_member_get(context, session, member_id)
        for service_ref in services_ref:
            if service_ref.role_id == member_id:
                service_ref.delete(session=session)


def _check_role_id(role_id):
    """
    check if the given role id is valid before executing operations. For
    now, we only check its length. The original purpose of this method is
    wrapping the different behaviors between MySql and DB2 when the role id
    length is longer than the defined length in database model.
    :param role_id: The id of the role we want to check
    :return: Raise NoFound exception if given role id is invalid
    """
    if (role_id and
            len(role_id) > models.Role.id.property.columns[0].type.length):
        raise exception.NotFound()


@retry
@utils.no_4byte_params
def _role_update(context, values, role_id):
    """
    Used internally by role_add and role_update

    :param context: Request context
    :param values: A dict of attributes to set
    :param role_id: If None, create the role, otherwise, find and update it
    """

    # NOTE(jbresnah) values is altered in this so a copy is needed
    values = values.copy()
    if 'vip' in values:
        msg = 'Can not update vip for role'
        raise ValueError(msg)

    services_values = dict()
    session = get_session()
    with session.begin():
        if role_id:
            role_ref = _role_get(context, role_id, session=session)
        else:
            role_ref = models.Role()

        if role_id:
            if 'services' in values:
                orig_services = list(eval(values['services']))
                services_ref = \
                    _role_service_member_get(context, session, role_id)

                if services_ref:
                    for service_id in orig_services:
                        service_flag = 0
                        for service_ref in services_ref:
                            if service_ref.service_id == service_id:
                                service_flag = 1
                                break

                        if service_flag == 0:
                            role_service_ref = models.ServiceRole()
                            services_values['role_id'] = role_id
                            services_values['service_id'] = service_id
                            _update_values(role_service_ref, services_values)
                            role_service_ref.save(session=session)
                else:
                    for service_id in orig_services:
                        role_service_ref = models.ServiceRole()
                        services_values['role_id'] = role_id
                        services_values['service_id'] = service_id
                        _update_values(role_service_ref, services_values)
                        role_service_ref.save(session=session)

            _drop_protected_attrs(models.Role, values)
            # NOTE(iccha-sethi): updated_at must be explicitly set in case
            #                   only ImageProperty table was modifited
            values['updated_at'] = timeutils.utcnow()

            query = \
                session.query(models.Role).filter_by(
                    id=role_id).filter_by(deleted=False)
            # Validate fields for roles table. This is similar to what is done
            # for the query result update except that we need to do it prior
            # in this case.
            # TODO(dosaboy): replace this with a dict comprehension once py26
            #                support is deprecated.
            keys = values.keys()
            for k in keys:
                if k not in role_ref.to_dict():
                    del values[k]
            updated = query.update(values, synchronize_session='fetch')

            if not updated:
                msg = (_('update role_id %(role_id)s failed') %
                       {'role_id': role_id})
                raise exception.Conflict(msg)

            role_ref = _role_get(context, role_id, session=session)
        else:
            role_ref.update(values)
            _update_values(role_ref, values)
            try:
                role_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("role ID %s already exists!"
                                          % values['id'])
            if 'services' in values:
                orig_services = list(eval(values['services']))
                for service_id in orig_services:
                    role_service_ref = models.ServiceRole()
                    services_values['role_id'] = role_ref.id
                    services_values['service_id'] = service_id
                    _update_values(role_service_ref, services_values)
                    role_service_ref.save(session=session)

    return role_get(context, role_ref.id)


def role_update(context, role_id, values):
    """
    Set the given properties on an role and update it.

    :raises NotFound if role does not exist.
    """
    return _role_update(context, values, role_id)


@retry
def _role_get(context, role_id, session=None, force_show_deleted=False):
    """Get an role or raise if it does not exist."""
    _check_role_id(role_id)
    session = session or get_session()

    try:
        query = \
            session.query(models.Role).filter_by(
                id=role_id).filter_by(deleted=False)
        # filter out deleted items if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)

        role = query.one()

    except sa_orm.exc.NoResultFound:
        msg = "No role found with ID %s" % role_id
        LOG.debug(msg)
        raise exception.NotFound(msg)

    return role


def role_get(context, role_id, session=None, force_show_deleted=False):
    role = _role_get(context, role_id, session=session,
                     force_show_deleted=force_show_deleted)
    return role


def role_add(context, values):
    """Add an role from the values dictionary."""
    return _role_update(context, values, None)


@retry
def role_destroy(context, role_id):
    """Destroy the role or raise if it does not exist."""
    session = get_session()
    with session.begin():
        delete_service_disks_by_role(role_id, session=session)

        try:
            delete_cinder_volumes_by_role(role_id, session=session)
        except Exception as e:
            LOG.warn(e)
        role_ref = _role_get(context, role_id, session=session)
        role_ref.update({'deleted': True})
        role_host_member_delete(context, role_id, session=session)
        role_service_member_delete(context, role_id, session=session)
        vip_delete(context, role_id=role_id, session=session)

    return role_ref


# don't use this to get vip from now on. use vips_get instead
@retry
def role_get_all(context, filters=None, marker=None, limit=None,
                 sort_key=None, sort_dir=None):
    """
    Get all hosts that match zero or more filters.

    :param filters: dict of filter keys and values. If a 'properties'
                    key is present, it is treated as a dict of key/value
                    filters on the host properties attribute
    :param marker: host id after which to start page
    :param limit: maximum number of hosts to return
    :param sort_key: list of host attributes by which results should be sorted
    :param sort_dir: directions in which results should be sorted (asc, desc)
    """
    sort_key = ['created_at'] if not sort_key else sort_key

    default_sort_dir = 'desc'

    if not sort_dir:
        sort_dir = [default_sort_dir] * len(sort_key)
    elif len(sort_dir) == 1:
        default_sort_dir = sort_dir[0]
        sort_dir *= len(sort_key)

    filters = copy.deepcopy(filters) if filters else {}

    showing_deleted = 'changes-since' in filters or filters.get('deleted',
                                                                False)
    marker_role = None
    if marker is not None:
        marker_role = _role_get(
            context, marker, force_show_deleted=showing_deleted)

    for key in ['created_at', 'id']:
        if key not in sort_key:
            sort_key.append(key)
            sort_dir.append(default_sort_dir)

    session = get_session()
    query = session.query(models.Role).filter_by(deleted=False)
    if 'cluster_id' in filters:
        query = query.filter_by(cluster_id=filters.pop('cluster_id'))
    if 'name' in filters:
        query = query.filter_by(name=filters.pop('name'))
    if 'type' in filters:
        query = query.filter_by(type=filters.pop('type'))
    query = _paginate_query(query, models.Role, limit,
                            sort_key,
                            marker=marker_role,
                            sort_dir=None,
                            sort_dirs=sort_dir)

    roles = []
    for role in query.all():
        role_dict = role.to_dict()
        # If uninstalling tecs, we reset the role_progress value to (100 - role_progress)
        # for showing data on client. Because role_progress will reduce from 100 to 0 and
        #  role_status will be set to 'init', when uninstalling is finished.
        #  So that installing could be started at next time.
        status = role_dict.get('status', None)
        progress = role_dict.get('progress', None)
        if (status in ["uninstalling", "uninstall-failed"]
                and isinstance(progress, types.LongType)):
            role_dict['progress'] = 100 - progress
            role_dict["status"] = status
        if role_dict.get('cluster_id'):
            role_dict['vip'] = get_mgnt_vip_by_role_detail(context, role_dict)
        else:
            LOG.info("No cluster id got for role %s" % role_dict['name'])
        roles.append(role_dict)
    return roles


@retry
def role_services_get(context, role_id, session=None, force_show_deleted=False):
    """Get an role or raise if it does not exist."""
    _check_role_id(role_id)
    session = session or get_session()

    try:
        query = session.query(models.ServiceRole).filter_by(
            role_id=role_id).filter_by(deleted=False)
        # filter out deleted items if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)

    except sa_orm.exc.NoResultFound:
        msg = "No role found with ID %s" % role_id
        LOG.debug(msg)
        raise exception.NotFound(msg)

    roles = []
    for role in query.all():
        role_dict = role.to_dict()
        roles.append(role_dict)
    return roles


@retry
def get_host_roles(context, role_id, session=None, force_show_deleted=False):
    """Get an role or raise if it does not exist."""
    _check_role_id(role_id)
    session = session or get_session()
    role_hosts = []
    try:
        group_roles = group_roles_get(context,
                                      role_id=role_id, session=session)
        for group_role in group_roles:
            group_hosts = _group_hosts_get(
                context, group_id=group_role['group_id'], session=session)
            for group_host in group_hosts:
                group_host_ref = group_host[0]
                group_host_dict = group_host_ref.to_dict()
                role_hosts.append(group_host_dict)
    except sa_orm.exc.NoResultFound:
        msg = "No role found with ID %s" % role_id
        LOG.error(msg)
        raise exception.NotFound(msg)
    return role_hosts


@retry
def role_host_destroy(context, role_id):
    """Destroy the role or raise if it does not exist."""
    session = get_session()
    with session.begin():
        role_ref = _role_get(context, role_id, session=session)
        role_host_member_delete(context, role_id)
    return role_ref


@retry
def delete_service_disks_by_role(role_id, session=None):
    if session is None:
        session = get_session()
    service_disks_query = session.query(models.ServiceDisk).filter_by(
        role_id=role_id).filter_by(deleted=False)
    delete_time = timeutils.utcnow()
    service_disks_query.update({"deleted": True, "deleted_at": delete_time})


@retry
def delete_cinder_volumes_by_role(role_id, session=None):
    if session is None:
        session = get_session()
    cinder_volumes_query = session.query(models.CinderVolume).filter_by(
        role_id=role_id).filter_by(deleted=False)
    delete_time = timeutils.utcnow()
    cinder_volumes_query.update({"deleted": True, "deleted_at": delete_time})


@retry
def delete_optical_switchs_by_role(role_id, session=None):
    if session is None:
        session = get_session()
    optical_switchs_query = session.query(models.OpticalSwitch).filter_by(
        role_id=role_id).filter_by(deleted=False)
    delete_time = timeutils.utcnow()
    optical_switchs_query.update({"deleted": True,
                                  "deleted_at": delete_time})


@retry
def role_host_update(context, role_host_id, values):
    """Update the host_roles or raise if it does not exist."""
    update_hwinfo_change(context)
    _check_role_host_id(role_host_id)
    session = get_session()
    with session.begin():
        query = session.query(models.HostRole).filter_by(id=role_host_id)
        updated = query.update(values, synchronize_session='fetch')
        if not updated:
            msg = (_('update role_host_id %(role_host_id)s failed') %
                   {'role_host_id': role_host_id})
            raise exception.Conflict(msg)
        return


def _check_role_host_id(role_host_id):
    """
    check if the given role id is valid before executing operations. For
    now, we only check its length. The original purpose of this method is
    wrapping the different behaviors between MySql and DB2 when the role id
    length is longer than the defined length in database model.
    :param role_host_id: The id of the role we want to check
    :return: Raise NoFound exception if given role id is invalid
    """
    if (role_host_id and
            len(role_host_id) > models.HostRole.id.property.columns[0].type.length):
        raise exception.NotFound()


@retry
def cluster_destroy(context, cluster_id):
    """Destroy the project or raise if it does not exist."""
    session = get_session()
    with session.begin():
        logicnetwork_query = session.query(models.LogicNetwork).filter_by(
            cluster_id=cluster_id).filter_by(deleted=False)
        delete_time = timeutils.utcnow()
        for logicnetwork_info in logicnetwork_query.all():
            query_subnet = session.query(models.Subnet).filter_by(
                logic_network_id=logicnetwork_info.id).filter_by(deleted=False)
            for subnet_info in query_subnet.all():
                query_float_ip_range = session.query(
                    models.FloatIpRange).filter_by(
                    subnet_id=subnet_info.id).filter_by(deleted=False)
                query_float_ip_range.update(
                    {"deleted": True, "deleted_at": delete_time})

                query_dns_nameservers = session.query(
                    models.DnsNameservers).filter_by(
                    subnet_id=subnet_info.id).filter_by(deleted=False)
                query_dns_nameservers.update(
                    {"deleted": True, "deleted_at": delete_time})
            query_subnet.update({"deleted": True, "deleted_at": delete_time})
            delete_network_ip_range(
                context, logicnetwork_info.id, session=session)
        logicnetwork_query.update(
            {"deleted": True, "deleted_at": delete_time})

        router_query = session.query(models.Router).filter_by(
            cluster_id=cluster_id).filter_by(deleted=False)
        router_query.update({"deleted": True, "deleted_at": delete_time})

        # deleted network related info in db
        delete_networks_info_by_cluster_id(context, cluster_id)

        role_query = session.query(models.Role).filter_by(
            cluster_id=cluster_id).filter_by(deleted=False)
        for role_info in role_query.all():
            query_config_set_id = session.query(models.ConfigSet).filter_by(
                id=role_info.config_set_id).filter_by(deleted=False)
            for config_set_id_info in query_config_set_id.all():
                config_set_item = session.query(
                    models.ConfigSetItem).filter_by(
                    config_set_id=config_set_id_info.id).filter_by(
                    deleted=False)
                config_set_item.update(
                    {"deleted": True, "deleted_at": delete_time})
            query_config_set_id.update(
                {"deleted": True, "deleted_at": delete_time})

            query_service_role = session.query(models.ServiceRole).filter_by(
                role_id=role_info.id).filter_by(deleted=False)
            query_service_role.update(
                {"deleted": True, "deleted_at": delete_time})
            delete_service_disks_by_role(role_info.id, session)
            delete_cinder_volumes_by_role(role_info.id, session)
            delete_optical_switchs_by_role(role_info.id, session)
        role_query.update({"deleted": True, "deleted_at": delete_time})

        _delete_cluster_host(context, cluster_id, session)

        cluster_component_query = session.query(models.ComponentConfig). \
            filter_by(cluster_id=cluster_id).filter_by(deleted=False)
        for component_config in cluster_component_query.all():
            component_config.delete(session=session)
        cluster_version_delete(context, cluster_id)
        del_cluster_config(context, cluster_id)
        cluster_task_query = session.query(models.Task). \
            filter_by(cluster_id=cluster_id).filter_by(deleted=False)
        cluster_tasks = cluster_task_query.all()
        for cluster_task in cluster_tasks:
            task_delete(context, cluster_task['id'], session=session)
        project_ref = _cluster_get(context, cluster_id, session=session)
        project_ref.delete(session=session)
    return project_ref


def _delete_cluster_host(context, cluster_id, session):
    cluster_host_query = session.query(models.ClusterHost).filter_by(
        cluster_id=cluster_id).filter_by(deleted=False)
    cluster_hosts = cluster_host_query.all()
    for cluster_host in cluster_hosts:
        # delete host role which all the roles belong to this cluster
        try:
            host_ref = _host_get(
                context, cluster_host.host_id, session=session)
            host_ref.update({'status': 'init'})
        except exception.NotFound:
            LOG.warn(f'host {cluster_host.host_id} not found in db')
            continue
    delete_cluster_host(context, cluster_id, session=session)


@retry
def delete_networks_info_by_cluster_id(context, cluster_id, session=None):
    # according cluster_id delete networks table records
    # sync delete assigned_networks table  related records
    # sync delete cluster_networks tablerelated records
    session = session or get_session()
    delete_time = timeutils.utcnow()
    cluster_network_ids = get_cluster_network(context, cluster_id)
    for network_id in cluster_network_ids:
        network_ref = session.query(models.Network).filter_by(
            id=network_id).filter_by(deleted=False).one()
        network_cluster_ids = get_network_clusters_id(context, network_id)
        if len(network_cluster_ids) > 1:
            # 平面既被paas使用，又被tecs使用，删除时，不能删除平面，但是要清空used_ips
            cluster = _cluster_get(context, cluster_id, session=session)
            if getattr(cluster, 'type') == 'OpenPalette':
                used_ips = '[]'
                update_used_ips_to_ip_ranges(
                    context, used_ips, network_id, session=session)
            # 网络平面被多集群使用，需要更新networks表内的cluster_id为另一个集群的id
            for cl_id in network_cluster_ids:
                if cl_id == cluster_id:
                    continue
                network_ref.update({'cluster_id': cl_id})
                break
            continue
        assigned_network_ref = session.query(
            models.AssignedNetworks).filter_by(
            network_id=network_id).filter_by(deleted=False).all()
        for assigned_net_ref in assigned_network_ref:
            assigned_net_ref.update(
                {"deleted": True, "deleted_at": delete_time})
        delete_network_ip_range(context, network_id, session=session)
        network_ref.update({"deleted": True, "deleted_at": delete_time})
    delete_vips_with_cluster_id(
        context, cluster_id, session=session)
    delete_cluster_network(context, cluster_id, session=session)


@retry
def delete_vips_with_cluster_id(context,
                                cluster_id,
                                session=None):
    session = session or get_session()
    role_query = session.query(models.Role).filter_by(
        cluster_id=cluster_id).filter_by(
            deleted=False).all()
    cluster_roles_id = []
    for role in role_query:
        cluster_roles_id.append(role.id)
    cluster_networks = get_cluster_network(context,
                                           cluster_id,
                                           session=session)
    vips = vips_get(context, {})
    for vip in vips:
        if (vip.role_id in cluster_roles_id and
                vip.network_id in cluster_networks):
            vip_delete(context,
                       role_id=vip.role_id,
                       network_id=vip.network_id,
                       session=session)
    LOG.info("Delete cluster:%s vip in vips." % cluster_id)


def get_default_value(ptype):
    for t in ["CHAR", "VARCHAR", "TEXT", "STRING"]:
        if t in ptype.upper():
            return ""
    for t in ["SMALLINT", "INTEGER", "BIGINT"]:
        if t in ptype.upper():
            return 0

    for t in ["TIMESTAMP", "DATETIME"]:
        if t in ptype.upper():
            return datetime.date(1, 1, 1)
    return None


def get_sort_keys_default_values(model, sort_keys):
    columns_list = list(inspect(model).columns)
    sort_keys_default_values = {}

    for col_attr in columns_list:
        if col_attr.name not in sort_keys:
            continue
        sort_keys_default_values[col_attr.name] = \
            get_default_value(str(col_attr.type))
    return sort_keys_default_values


@retry
def _paginate_query(query, model, limit, sort_keys, marker=None,
                    sort_dir=None, sort_dirs=None):
    """Returns a query with sorting / pagination criteria added.

    Pagination works by requiring a unique sort_key, specified by sort_keys.
    (If sort_keys is not unique, then we risk looping through values.)
    We use the last row in the previous page as the 'marker' for pagination.
    So we must return values that follow the passed marker in the order.
    With a single-valued sort_key, this would be easy: sort_key > X.
    With a compound-values sort_key, (k1, k2, k3) we must do this to repeat
    the lexicographical ordering:
    (k1 > X1) or (k1 == X1 && k2 > X2) or (k1 == X1 && k2 == X2 && k3 > X3)

    We also have to cope with different sort_directions.

    Typically, the id of the last row is used as the client-facing pagination
    marker, then the actual marker object must be fetched from the db and
    passed in to us as marker.

    :param query: the query object to which we should add paging/sorting
    :param model: the ORM model class
    :param limit: maximum number of items to return
    :param sort_keys: array of attributes by which results should be sorted
    :param marker: the last item of the previous page; we returns the next
                    results after this value.
    :param sort_dir: direction in which results should be sorted (asc, desc)
    :param sort_dirs: per-column array of sort_dirs, corresponding to sort_keys

    :rtype: sqlalchemy.orm.query.Query
    :return: The query with sorting/pagination added.
    """

    if 'id' not in sort_keys:
        # TODO(justinsb): If this ever gives a false-positive, check
        # the actual primary key, rather than assuming its id
        LOG.warn(_LW('Id not in sort_keys; is sort_keys unique?'))

    assert (not (sort_dir and sort_dirs))

    # Default the sort direction to ascending
    if sort_dirs is None and sort_dir is None:
        sort_dir = 'asc'

    # Ensure a per-column sort direction
    if sort_dirs is None:
        sort_dirs = [sort_dir for _sort_key in sort_keys]

    assert (len(sort_dirs) == len(sort_keys))

    # Add sorting
    for current_sort_key, current_sort_dir in zip(sort_keys, sort_dirs):
        sort_dir_func = {
            'asc': sqlalchemy.asc,
            'desc': sqlalchemy.desc,
        }[current_sort_dir]

        try:
            sort_key_attr = getattr(model, current_sort_key)
        except AttributeError:
            raise exception.InvalidSortKey()
        query = query.order_by(sort_dir_func(sort_key_attr))

    sort_keys_default_value = get_sort_keys_default_values(model, sort_keys)

    # Add pagination
    if marker is not None:
        marker_values = []
        for sort_key in sort_keys:
            v = getattr(marker, sort_key)
            if v is None:
                v = sort_keys_default_value[sort_key]
            marker_values.append(v)

        # Build up an array of sort criteria as in the docstring
        criteria_list = []
        for i in range(len(sort_keys)):
            crit_attrs = []
            for j in range(i):
                model_attr = getattr(model, sort_keys[j])
                default = sort_keys_default_value[sort_keys[j]]
                attr = sa_sql.expression.case([(model_attr != default,
                                                model_attr), ],
                                              else_=default)
                crit_attrs.append((attr == marker_values[j]))

            model_attr = getattr(model, sort_keys[i])
            default = sort_keys_default_value[sort_keys[i]]
            attr = sa_sql.expression.case([(model_attr != default,
                                            model_attr), ],
                                          else_=default)
            if sort_dirs[i] == 'desc':
                crit_attrs.append((attr < marker_values[i]))
            elif sort_dirs[i] == 'asc':
                crit_attrs.append((attr > marker_values[i]))
            else:
                raise ValueError(_("Unknown sort direction, "
                                   "must be 'desc' or 'asc'"))

            criteria = sa_sql.and_(*crit_attrs)
            criteria_list.append(criteria)

        f = sa_sql.or_(*criteria_list)
        query = query.filter(f)

    if limit is not None:
        query = query.limit(limit)

    return query


@retry
def host_get_all(context, filters=None, marker=None, limit=None,
                 sort_key=None, sort_dir=None):
    """
    Get all hosts that match zero or more filters.

    :param filters: dict of filter keys and values. If a 'properties'
                    key is present, it is treated as a dict of key/value
                    filters on the host properties attribute
    :param marker: host id after which to start page
    :param limit: maximum number of hosts to return
    :param sort_key: list of host attributes by which results should be sorted
    :param sort_dir: directions in which results should be sorted (asc, desc)
    """
    sort_key = ['created_at'] if not sort_key else sort_key

    default_sort_dir = 'desc'

    if not sort_dir:
        sort_dir = [default_sort_dir] * len(sort_key)
    elif len(sort_dir) == 1:
        default_sort_dir = sort_dir[0]
        sort_dir *= len(sort_key)

    filters = copy.deepcopy(filters) if filters else {}

    showing_deleted = 'changes-since' in filters or filters.get('deleted',
                                                                False)

    marker_host = None
    if marker is not None:
        marker_host = _host_get(context,
                                marker,
                                force_show_deleted=showing_deleted)

    for key in ['created_at', 'id']:
        if key not in sort_key:
            sort_key.append(key)
            sort_dir.append(default_sort_dir)
    session = get_session()
    query = session.query(models.Host).filter_by(deleted=showing_deleted)
    if 'status' in filters:
        status = filters.pop('status')
        query = query.filter_by(status=status)
    if 'name' in filters:
        name = filters.pop('name')
        query = query.filter_by(name=name)
    if 'task_id' in filters:
        task_id = filters.pop('task_id')
        query = query.filter(models.Host.tasks.any(id=task_id))
    if 'node_type' in filters:
        nodetypes = filters.pop('node_type').split(',')
        node_type_rule = []
        for nodetype in nodetypes:
            nodetype = '%' + nodetype + '%'
            node_type_rule.append(models.Host.node_type.like([nodetype]))
        query = query.filter(sqlalchemy.or_(*node_type_rule))
    if 'cluster_id' in filters:
        cluster_id = filters.pop('cluster_id')
        query = query.filter(models.ClusterHost.cluster_id == cluster_id)
        query = query.filter(models.ClusterHost.host_id == models.Host.id)
        query = query.filter(models.ClusterHost.deleted == undeleted_flag)
    query = _paginate_query(query, models.Host, limit,
                            sort_key,
                            marker=marker_host,
                            sort_dir=None,
                            sort_dirs=sort_dir)

    hosts = []
    for host in query.all():
        host_dict = host.to_dict()
        host_dict['tasks'] = []
        if host['tasks']:
            for task in host['tasks']:
                host_dict['tasks'].append(task)

        groups_detail = session.query(models.GroupHost). \
            filter_by(deleted=False).filter_by(host_id=host_dict['id']).all()
        host_groups_id = []
        for group_info in groups_detail:
            if group_info.get('group_id'):
                host_dict['group_id'] = group_info['group_id']
            else:
                host_dict['group_id'] = ""
            host_groups_id.append(group_info['group_id'])
        host_dict['groups_id'] = host_groups_id
        hosts.append(host_dict)
    return hosts


def _drop_protected_attrs(model_class, values):
    """
    Removed protected attributes from values dictionary using the models
    __protected_attributes__ field.
    """
    for attr in model_class.__protected_attributes__:
        if attr in values:
            del values[attr]


def create_task_hosts(task_id: str, host_ids: list) -> None:
    _task_host_create(None, task_id, {"hosts": host_ids})


@retry
def _task_host_create(context, task_id, values, session=None):
    task_hosts = []
    """Create an TaskHost object"""
    session = session or get_session()
    for host in values["hosts"]:
        task_host = {
            "task_id": task_id,
            "host_id": host}
        task_host_ref = models.TaskHost()
        task_host_ref.update(task_host)
        _update_values(task_host_ref, task_host)
        try:
            task_host_ref.save(session=session)
        except db_exception.DBDuplicateEntry:
            raise exception.Duplicate("task host %s already exists!"
                                      % task_host)
        task_hosts.append(task_host)
    return task_hosts


@retry
def del_version_dispatch_status(
        version_id: str | None = None, hosts_id: Iterable[str] | None = None,
        session: Session | None = None) -> None:
    if not version_id and not hosts_id:
        return
    session = session or get_session()
    query = session.query(models.DispatchVersionStatus)
    if version_id:
        query = query.filter_by(version_id=version_id)
    if hosts_id:
        if not isinstance(hosts_id, list):
            hosts_id = [h for h in hosts_id]
        query = query.filter(models.DispatchVersionStatus.host_id.in_(hosts_id))
    query.delete()


@retry
def del_target_status(target_ids, hosts_id=None, session=None):
    session = session or get_session()
    for target_id in target_ids:
        if not hosts_id:
            session.query(models.TargetStatus).filter_by(
                target_id=target_id).delete()
        else:
            for host_id in hosts_id:
                session.query(models.TargetStatus).filter_by(
                    target_id=target_id).filter_by(
                    host_id=host_id).delete()


@retry
def update_task_host_batch(context, task_id, values,
                           deleted_hosts_id=None, upgrade_hosts_id=None):
    # {u'1': [u'911c47d4-43ee-4b03-9643-04e9d4d440e4'],
    # u'2': [u'4ed9d596-fc64-49e1-9f80-fae99dd6ae85',
    # u'0c56c46e-3ea8-4701-961e-76c20782803f']}
    session = get_session()
    if isinstance(deleted_hosts_id, list):
        for host_id in deleted_hosts_id:
            session.query(models.TaskHost).filter_by(task_id=task_id)\
                .filter_by(host_id=host_id).update({"deleted": True})
        for host_id in upgrade_hosts_id:
            session.query(models.TaskHost).filter_by(task_id=task_id)\
                .filter_by(host_id=host_id).update({"deleted": False})
    else:
        session.query(models.TaskHost).filter_by(task_id=task_id).delete()
        for batch, host_id_list in values.items():
            for host_id in host_id_list:
                task_host = {"task_id": task_id,
                             "host_id": host_id, "batch": batch}
                task_host_ref = models.TaskHost()
                task_host_ref.update(task_host)
                _update_values(task_host_ref, task_host)
                try:
                    task_host_ref.save(session=session)
                except db_exception.DBDuplicateEntry:
                    raise exception.Duplicate(
                        "task host already exists, host_id: %s, batch: %s" %
                        (host_id, batch))
                # session.query(models.TaskHost).filter_by(task_id=task_id, deleted=False)\
                #     .filter_by(host_id=host_id).update({"batch": batch})


@retry
def delete_task_host_by_id(id: str) -> None:
    """Delete host from task_host by id"""
    session = get_session()
    session.query(models.TaskHost).filter_by(id=id).delete()


def _task_host_delete(context, session, host_id):
    """Delete host from task_host"""
    query = session.query(models.TaskHost).filter_by(
        host_id=host_id).filter_by(deleted=False)
    task_host_ref = query.all()
    for task_host in task_host_ref:
        task_host.delete(session=session)


def get_task_hosts(context, task_id, session=None):
    return _task_host_get(context, task_id, session)


@retry
def update_task_hosts(task_id, values, hosts_id=None):
    session = get_session()
    task_hosts_ref = session.query(models.TaskHost).filter_by(
        task_id=task_id).filter_by(deleted=False)
    if hosts_id:
        task_hosts_ref = task_hosts_ref.filter(
            models.TaskHost.host_id.in_(hosts_id))
    if not task_hosts_ref:
        msg = ("hosts is not found for task %s." % task_id)
        raise exception.Invalid(msg)

    task_hosts_ref.update(values, synchronize_session=False)


@retry
def _task_host_get(context, task_id, session=None):
    """Fetch an TaskHost entity by task_id"""
    session = session or get_session()
    query = session.query(models.TaskHost)
    query = query.filter_by(task_id=task_id)
    try:
        task_hosts_ref = query.all()
    except sa_orm.exc.NoResultFound:
        msg = ("TaskInfo was not found for task with id %(task_id)s" %
               {'task_id': task_id})
        LOG.debug(msg)
        task_hosts_ref = None

    return task_hosts_ref


@retry
def list_processing_autoscale_hosts(context, session=None):
    session = session or get_session()
    query = session.query(models.Host.id).filter_by(deleted=False)
    existed_hosts = []
    for ref in query.all():
        existed_hosts.append(ref.id)

    query = session.query(models.ComputerAutoscaleModel).\
        filter_by(deleted=False)
    filters = [
        models.Task.deleted == undeleted_flag,
        models.Task.status == "processing",
        models.Task.id == models.ComputerAutoscaleModel.task_id,
        models.Host.deleted == undeleted_flag
    ]
    query = query.filter(sa_sql.and_(*filters))
    refs = []
    for ref in query.all():
        if ref.host_id not in existed_hosts or \
                ref.model_id not in existed_hosts:
            continue
        refs.append(ref.to_dict())
    return refs


@retry
def _list_computer_autoscale_hosts(context, task_id, session=session):
    session = session or get_session()
    query = session.query(
        models.ComputerAutoscaleModel).filter_by(task_id=task_id)
    refs = query.all()
    return refs


@retry
def list_computer_autoscale_hosts(context, task_id):
    session = get_session()
    refs_tmp = _list_computer_autoscale_hosts(
        context, task_id, session=session)
    refs = [ref.to_dict() for ref in refs_tmp]
    # return _computre_autoscale_host_format(refs)
    return refs


def sort_computer_autoscale_host(context, filters, session):
    query = session.query(models.ComputerAutoscaleModel)
    if filters.get('host_id'):
        query = query.filter_by(host_id=filters['host_id'])
    if filters.get('task_id'):
        query = query.filter_by(task_id=filters['task_id'])
    refs = query.all()
    return refs


@retry
def set_computer_autoscale_host_model(context, host_id, task_id,
                                      model_host_id='', ip_info=[]):
    session = get_session()
    filters = {'host_id': host_id,
               'task_id': task_id}
    if ip_info:
        values = {'ip_info': ip_info}
        ip_infos = session.query(models.ComputerAutoscaleModel.ip_info). \
            filter(models.ComputerAutoscaleModel.task_id == task_id). \
            filter(models.ComputerAutoscaleModel.host_id != host_id).all()
        existed_ips = []
        for node in ip_infos:
            for ip in node[0]:
                if ip['ip']:
                    existed_ips.append(ip['ip'])
        for ip in ip_info:
            if ip['ip'] and ip['ip'] in existed_ips:
                raise exception.Duplicate(
                    "node ip %s repeat, please check" % ip['ip'])
    else:
        values = {'model_id': model_host_id,
                  'ip_info': []}
    refs = sort_computer_autoscale_host(context, filters, session)
    ref = refs[0]
    _update_values(ref, values)
    ref.save(session=session)
    return ref.to_dict()


@retry
def _add_autoscale_hosts(context, task_id, values, session=None):
    """add checked host waiting for autoscale to
    computer_autoscale_model table"""
    autoscale_hosts = []
    session = session or get_session()
    for host in values["hosts"]:
        autoscale_host = {'task_id': task_id,
                          'host_id': host}
        computer_autoscale_model_ref = models.ComputerAutoscaleModel()
        _update_values(computer_autoscale_model_ref, autoscale_host)
        try:
            computer_autoscale_model_ref.save(session=session)
        except db_exception.DBDuplicateEntry:
            raise exception.Duplicate(
                "Autoscale host %s already exists." % host)
        autoscale_hosts.append(autoscale_host)


def _autoscale_host_delete(context, session, host_id):
    """Delete host from computer_autoscale_model"""
    query = session.query(models.ComputerAutoscaleModel).filter_by(
        host_id=host_id).filter_by(deleted=False)
    autoscale_host_ref = query.all()
    for autoscale_host in autoscale_host_ref:
        autoscale_host.delete(session=session)


@retry
def task_create(context: Any, values: dict,
                session: session.Session | None = None) -> models.Task:
    """Create a task object"""
    normal_mode_allow_tasks = \
        ['paas_system_mode', "silence_upgrade", "silence_rollback",
         "Network Reconfiguration", "template_exportation"]
    if values.get('type') not in normal_mode_allow_tasks and \
            not is_paas_in_engineering_mode(context):
        raise exception.Forbidden(
            "paas is not in engineering mode, task create is forbidden")
    values = values.copy()
    session = session or get_session()
    with session.begin():
        task_host_values = _pop_task_host_values(values)
        task_ref = models.Task()
        _task_update(context, task_ref, values, session=session)
        if task_host_values.get('hosts'):
            _task_host_create(context, task_ref.id,
                              task_host_values, session=session)
        if values.get("type") in ('computer_autoscale', 'computer_replacement',
                                  'Paas Minion Replace',
                                  'Paas Controller Replace'):
            _add_autoscale_hosts(context,
                                 task_ref.id,
                                 task_host_values,
                                 session=session)

    return task_get(context, task_ref.id, session)


def _pop_task_host_values(values):
    task_host_values = {}
    for k, v in copy.deepcopy(list(values.items())):
        if k in ['hosts']:
            values.pop(k)
            task_host_values[k] = v
    return task_host_values


@retry
def task_update(context, task_id, values, session=None):
    """Update a task object"""

    session = session or get_session()

    with session.begin():
        task_hosts_values = _pop_task_host_values(values)
        task_ref = _task_get(context, task_id, session)
        _drop_protected_attrs(models.Task, values)
        values['updated_at'] = timeutils.utcnow()
        _task_update(context, task_ref, values, session)

        add_task_host_ids = []
        task_hosts_host_ids = []
        delete_taskhost_ids = []
        if task_hosts_values:
            task_hosts_refs = session.query(
                models.TaskHost).filter_by(task_id=task_id).all()
            for task_hosts_ref in task_hosts_refs:
                task_hosts_host_ids.append(task_hosts_ref.host_id)
                if task_hosts_ref.host_id not in task_hosts_values.get('hosts', []):
                    delete_taskhost_ids.append(task_hosts_ref.id)
            for host_id in task_hosts_values.get('hosts', []):
                if host_id not in task_hosts_host_ids:
                    add_task_host_ids.append(host_id)
            for delete_id in delete_taskhost_ids:
                session.query(models.TaskHost).filter_by(id=delete_id).delete()
        if add_task_host_ids:
            _task_host_create(context,
                              task_id,
                              {'hosts': add_task_host_ids},
                              session=session)
        if values.get('status', '') in ["complete", "aborted"]:
            session.query(models.TaskHost).filter_by(task_id=task_id).delete()
    return task_get(context, task_id, session)


def task_get(context, task_id, session=None, force_show_deleted=False):
    """Fetch a task entity by id"""
    task_ref = _task_get(context, task_id, session=session)
    return _task_format(task_ref, task_ref['hosts'])


@retry
def task_delete(context, task_id, session=None):
    """Delete a task"""
    session = session or get_session()
    task_ref = _task_get(context, task_id, session=session)
    session.query(models.TaskHost).filter_by(task_id=task_ref['id']).delete()
    task_ref.delete(session=session)
    return _task_format(task_ref, task_hosts_ref=None)


def get_task_by_type(req, task_type):
    task_list = light_tasks_get(req.context, {'type': task_type})
    for task in task_list:
        if task['status'] in ["processing", "aborting"]:
            return task
    LOG.info('%s task not exist', task_type)
    return None


@retry
def light_tasks_get(context, filters=None):
    type_filter = filters.get('type') if filters else None
    status_filter = filters.get('status') if filters else None
    cluster_id_filter = filters.get('cluster_id') if filters else None
    session = get_session()
    task_cols = ['id', 'name', 'targets', 'type', 'cur_step', 'cluster_id',
                 'status', 'created_at', 'updated_at', 'expires_at']
    task_query = session.query(*[getattr(models.Task, column) for column in task_cols], models.TaskInfo). \
        outerjoin(models.TaskInfo, models.Task.id ==
                  models.TaskInfo.task_id). \
        filter(models.Task.deleted == undeleted_flag)
    if type_filter:
        task_query = task_query.filter(models.Task.type == type_filter)
    if status_filter:
        task_query = task_query.filter(models.Task.status == status_filter)
    if cluster_id_filter:
        task_query = task_query.filter(models.Task.cluster_id == cluster_id_filter)
    tasks = task_query.all()
    if not tasks:
        return []
    tasks_meta_dict = {}
    for item in tasks:
        task_meta = {}
        for index, column in enumerate(task_cols):
            task_meta[column] = item[index]
        task_meta['task_info'] = item[-1].to_dict() if item[-1] else {}
        task_meta['hosts'] = []
        tasks_meta_dict[task_meta['id']] = task_meta
    task_host_filters = [models.TaskHost.deleted == undeleted_flag,
                         models.TaskHost.task_id.in_(tasks_meta_dict.keys())]
    task_host_query = session.query(models.TaskHost.task_id, models.TaskHost.host_id).\
        filter(sa_sql.and_(*task_host_filters))
    task_hosts = task_host_query.all()
    for task_host in task_hosts:
        tasks_meta_dict[task_host[0]]['hosts'].append(task_host[1])
    return list(tasks_meta_dict.values())


@retry
def task_get_all(context, filters=None, marker=None, limit=None,
                 sort_key='created_at', sort_dir='desc', admin_as_user=False):
    """
    Get all tasks that match zero or more filters.

    :param filters: dict of filter keys and values.
    :param marker: task id after which to start page
    :param limit: maximum number of tasks to return
    :param sort_key: task attribute by which results should be sorted
    :param sort_dir: direction in which results should be sorted (asc, desc)
    :param admin_as_user: For backwards compatibility. If true, then return to
                      an admin the equivalent set of tasks which it would see
                      if it were a regular user
    :return: tasks set
    """
    filters = copy.deepcopy(filters) if filters else {}

    session = get_session()
    query = session.query(models.Task)

    showing_deleted = False

    if 'deleted' in filters:
        deleted_filter = filters.pop('deleted')
        query = query.filter_by(deleted=deleted_filter)
        showing_deleted = deleted_filter

    for (k, v) in filters.items():
        if v is not None:
            key = k
            if hasattr(models.Task, key):
                query = query.filter(getattr(models.Task, key) == v)

    marker_task = None
    if marker is not None:
        marker_task = _task_get(context, marker,
                                force_show_deleted=showing_deleted)

    sort_keys = ['created_at', 'id']
    if sort_key not in sort_keys:
        sort_keys.insert(0, sort_key)

    query = _paginate_query(query, models.Task, limit,
                            sort_keys,
                            marker=marker_task,
                            sort_dir=sort_dir)

    task_refs = query.all()
    tasks_meta = []
    tasks_id = []
    for task_ref in task_refs:
        tasks_meta.append(task_ref.to_dict())
        tasks_id.append(task_ref.id)
    task_infos_query = session.query(models.TaskInfo).filter(
        models.TaskInfo.task_id.in_(tasks_id)).filter_by(deleted=False).all()
    task_infos_meta = {}
    for task_info in task_infos_query:
        task_infos_meta[task_info.task_id] = task_info.to_dict()
    tasks = []
    for task in tasks_meta:
        task['task_info'] = task_infos_meta.get(task['id'], {})
        tasks.append(_task_format(task, task["hosts"]))

    return tasks


@retry
def _task_get(context, task_id, session=None, force_show_deleted=False):
    """Fetch a task entity by id"""
    session = session or get_session()
    query = session.query(models.Task).filter_by(id=task_id)

    if not force_show_deleted and not context.can_see_deleted:
        query = query.filter_by(deleted=False)
    try:
        task_ref = query.first()
        task_info = get_task_info(context, task_id)
        task_ref.update({'task_info': task_info})
    except sa_orm.exc.NoResultFound:
        msg = "No task found with ID %s" % task_id
        LOG.debug(msg)
        raise exception.TaskNotFound(task_id=task_id)
    return task_ref


def _task_update(context, task_ref, values, session=None):
    """Apply supplied dictionary of values to a task object."""
    values["deleted"] = False
    task_ref.update(values)
    task_ref.save(session=session)
    return task_ref


def _task_format(task_ref, task_hosts_ref=None):
    """Format a task ref for consumption outside of this module"""
    task_dict = {
        'id': task_ref['id'],
        'type': task_ref['type'],
        'cur_step': task_ref['cur_step'],
        'targets': task_ref['targets'],
        'status': task_ref['status'],
        'name': task_ref['name'],
        'cluster_id': task_ref['cluster_id'],
        'expires_at': task_ref['expires_at'],
        'created_at': task_ref['created_at'],
        'updated_at': task_ref['updated_at'],
        'deleted_at': task_ref['deleted_at'],
        'deleted': task_ref['deleted'],
        'hosts': [],
        'task_info': task_ref['task_info']
    }
    if task_hosts_ref:
        for task_host_ref in task_hosts_ref:
            task_dict['hosts'].append(task_host_ref['id'])
    return task_dict


def _update_values(ref, values):
    for k in values:
        if getattr(ref, k) != values[k]:
            setattr(ref, k, values[k])


def _project_network_member_format(member_ref):
    return {
        'id': member_ref['id'],
        'cluster_id': member_ref['cluster_id'],
        'network_id': member_ref['network_id'],
        'created_at': member_ref['created_at'],
        'updated_at': member_ref['updated_at']
    }


def _cluster_network_member_get(context, session, member_id):
    """Fetch an ClusterHost entity by id."""
    query = session.query(models.ClusterNetwork)
    query = query.filter(models.ClusterNetwork.id ==
                         member_id).filter_by(deleted=False)
    return query.one()


@retry
def _cluster_network_member_update(context, memb_ref, values, session=None):
    """Apply supplied dictionary of values to a Member object."""
    _drop_protected_attrs(models.ClusterNetwork, values)
    values["deleted"] = False
    memb_ref.update(values)
    memb_ref.save(session=session)
    return memb_ref


@retry
def cluster_network_member_update(context, values, member_id):
    """Update an ClusterNetwork object."""
    session = get_session()
    memb_ref = _cluster_network_member_get(context, session, member_id)
    _cluster_network_member_update(context, memb_ref, values, session)
    return _project_network_member_format(memb_ref)


def cluster_network_member_create(context, values, session=None):
    """Create an ClusterNetwork object."""
    memb_ref = models.ClusterNetwork()
    _cluster_network_member_update(context, memb_ref, values, session=session)
    return _project_network_member_format(memb_ref)


@retry
@utils.no_4byte_params
def _cluster_network_member_delete(context, memb_ref, session):
    memb_ref.delete(session=session)


@retry
def cluster_network_member_delete(context, member_id):
    """Delete an ClusterNetwork object."""
    session = get_session()
    member_ref = _cluster_network_member_get(context, session, member_id)
    _cluster_network_member_delete(context, member_ref, session)


@retry
def _cluster_network_member_find(context, session, cluster_id=None, network_id=None):
    query = session.query(models.ClusterNetwork)
    query = query.filter_by(deleted=False)

    if cluster_id is not None:
        query = query.filter(models.ClusterNetwork.cluster_id ==
                             cluster_id and models.ClusterNetwork.deleted == "0")
    if network_id is not None:
        query = query.filter(models.ClusterNetwork.network_id ==
                             network_id and models.ClusterNetwork.deleted == "0")
    else:
        query = query.filter(models.ClusterNetwork.deleted == "0")

    return query.all()


def cluster_network_member_find(context, cluster_id=None, network_id=None):
    """Find all members that meet the given criteria

    :param cluster_id: identifier of project entity
    :param network_id: network identifier
    """
    session = get_session()
    members = _cluster_network_member_find(
        context, session, cluster_id, network_id)
    return [_project_network_member_format(m) for m in members]


def _project_host_member_format(member_ref):
    """Format a member ref for consumption outside of this module."""
    return {
        'id': member_ref['id'],
        'cluster_id': member_ref['cluster_id'],
        'host_id': member_ref['host_id'],
        'created_at': member_ref['created_at'],
        'updated_at': member_ref['updated_at']
    }


@retry
def _cluster_host_member_get(context, session, member_id):
    """Fetch an ClusterHost entity by id."""
    query = session.query(models.ClusterHost)
    query = query.filter(models.ClusterHost.id ==
                         member_id).filter_by(deleted=False)
    return query.one()


@retry
def _cluster_host_member_update(context, memb_ref, values, session=None):
    """Apply supplied dictionary of values to a Member object."""
    _drop_protected_attrs(models.ClusterHost, values)
    if 'host_id' in values:
        host = host_get(context, values['host_id'], session=None,
                        force_show_deleted=False)
        host.status = "in-cluster"
        host.save(session=session)
    values["deleted"] = False
    memb_ref.update(values)
    memb_ref.save(session=session)
    return memb_ref


def cluster_host_member_update(context, values, member_id):
    """Update an ClusterHost object."""
    session = get_session()
    memb_ref = _cluster_host_member_get(context, session, member_id)
    _cluster_host_member_update(context, memb_ref, values, session)
    return _project_host_member_format(memb_ref)


def cluster_host_member_create(context, values, session=None):
    """Create an ClusterHost object."""
    memb_ref = models.ClusterHost()
    _cluster_host_member_update(context, memb_ref, values, session=session)
    return _project_host_member_format(memb_ref)


@retry
def _cluster_host_member_find(context, session, cluster_id=None, host_id=None):
    query = session.query(models.ClusterHost)
    query = query.filter_by(deleted=False)

    if cluster_id is not None:
        query = query.filter(models.ClusterHost.cluster_id == cluster_id
                             and models.ClusterHost.deleted == "0")
    if host_id is not None:
        query = query.filter(models.ClusterHost.host_id == host_id
                             and models.ClusterHost.deleted == "0")
    else:
        query = query.filter(models.ClusterHost.deleted == "0")

    return query.all()


@retry
@utils.no_4byte_params
def _cluster_host_member_delete(context, memb_ref, session):
    memb_ref.delete(session=session)


@retry
def cluster_host_member_delete(context, member_id):
    """Delete an ClusterHost object."""
    session = get_session()
    member_ref = _cluster_host_member_get(context, session, member_id)
    host_info = host_get(context, member_ref['host_id'], session)
    host_info['status'] = "init"
    host_update(context, member_ref['host_id'], dict(host_info))
    _cluster_host_member_delete(context, member_ref, session)
    session.query(models.TaskHost).filter_by(
        host_id=member_ref['host_id']).delete()
    host_interfaces = get_host_interface(context, member_ref['host_id'],
                                         None, session)
    for host_interface_info in host_interfaces:
        _delete_assigned_networks(context, host_interface_info.id, session)


def cluster_host_member_find(context, cluster_id=None, host_id=None):
    """Find all members that meet the given criteria

    :param cluster_id: identifier of project entity
    :param host_id: host identifier
    """
    session = get_session()
    members = _cluster_host_member_find(context, session, cluster_id, host_id)
    return [_project_host_member_format(m) for m in members]


@retry
def cluster_get_all(context, filters=None, marker=None, limit=None,
                    sort_key=None, sort_dir=None):
    """
    Get all hosts that match zero or more filters.

    :param filters: dict of filter keys and values. If a 'properties'
                    key is present, it is treated as a dict of key/value
                    filters on the host properties attribute
    :param marker: host id after which to start page
    :param limit: maximum number of hosts to return
    :param sort_key: list of host attributes by which results should be sorted
    :param sort_dir: directions in which results should be sorted (asc, desc)
    """
    sort_key = ['created_at'] if not sort_key else sort_key

    default_sort_dir = 'desc'

    if not sort_dir:
        sort_dir = [default_sort_dir] * len(sort_key)
    elif len(sort_dir) == 1:
        default_sort_dir = sort_dir[0]
        sort_dir *= len(sort_key)

    filters = filters or {}

    showing_deleted = 'changes-since' in filters or filters.get('deleted',
                                                                False)
    marker_cluster = None
    if marker is not None:
        marker_cluster = _cluster_get(context,
                                      marker,
                                      force_show_deleted=showing_deleted)

    for key in ['created_at', 'id']:
        if key not in sort_key:
            sort_key.append(key)
            sort_dir.append(default_sort_dir)

    session = get_session()
    query = session.query(models.Cluster).filter_by(deleted=False)
    if 'name' in filters:
        name = filters.pop('name')
        query = query.filter_by(name=name)
    if 'auto_scale' in filters:
        auto_scale = filters.pop('auto_scale')
        query = query.filter_by(auto_scale=auto_scale)
    if 'type' in filters:
        type = filters.pop('type')
        query = query.filter_by(type=type)
    query = _paginate_query(query, models.Cluster, limit,
                            sort_key,
                            marker=marker_cluster,
                            sort_dir=None,
                            sort_dirs=sort_dir)

    clusters = []
    for cluster in query.all():
        cluster_dict = cluster.to_dict()
        clusters.append(cluster_dict)
    return clusters


@retry
def component_get_all(context, filters=None, marker=None, limit=None,
                      sort_key=None, sort_dir=None):
    """
    Get all hosts that match zero or more filters.

    :param filters: dict of filter keys and values. If a 'properties'
                    key is present, it is treated as a dict of key/value
                    filters on the host properties attribute
    :param marker: host id after which to start page
    :param limit: maximum number of hosts to return
    :param sort_key: list of host attributes by which results should be sorted
    :param sort_dir: directions in which results should be sorted (asc, desc)
    """
    sort_key = ['created_at'] if not sort_key else sort_key

    default_sort_dir = 'desc'

    if not sort_dir:
        sort_dir = [default_sort_dir] * len(sort_key)
    elif len(sort_dir) == 1:
        default_sort_dir = sort_dir[0]
        sort_dir *= len(sort_key)

    filters = filters or {}

    showing_deleted = 'changes-since' in filters or filters.get('deleted',
                                                                False)
    marker_component = None
    if marker is not None:
        marker_component = _component_get(context,
                                          marker,
                                          force_show_deleted=showing_deleted)

    for key in ['created_at', 'id']:
        if key not in sort_key:
            sort_key.append(key)
            sort_dir.append(default_sort_dir)

    session = get_session()

    query = session.query(models.Component).filter_by(deleted=showing_deleted)

    query = _paginate_query(query, models.Component, limit,
                            sort_key,
                            marker=marker_component,
                            sort_dir=None,
                            sort_dirs=sort_dir)

    components = []
    for component in query.all():
        component_dict = component.to_dict()
        components.append(component_dict)
    return components


def _check_config_file_id(config_file_id):
    """
    check if the given config_file id is valid before executing operations. For
    now, we only check its length. The original purpose of this method is
    wrapping the different behaviors between MySql and DB2 when the config_file id
    length is longer than the defined length in database model.
    :param config_file_id: The id of the config_file we want to check
    :return: Raise NoFound exception if given config_file id is invalid
    """
    if (config_file_id and
            len(config_file_id) > models.ConfigFile.id.property.columns[0].type.length):
        raise exception.NotFound()


@retry
@utils.no_4byte_params
def _config_file_update(context, values, config_file_id):
    """
    Used internally by config_file_add and config_file_update

    :param context: Request context
    :param values: A dict of attributes to set
    :param config_file_id: If None, create the config_file, otherwise, find and update it
    """
    # NOTE(jbresnah) values is altered in this so a copy is needed
    values = values.copy()

    session = get_session()
    with session.begin():
        if config_file_id:
            config_file_ref = _config_file_get(
                context, config_file_id, session=session)
        else:
            config_file_ref = models.ConfigFile()
            # if config_file_ref.id is None:
            #    config_file_ref.id = str(uuid.uuid4())
        if config_file_id:
            # Don't drop created_at if we're passing it in...
            _drop_protected_attrs(models.ConfigFile, values)
            # NOTE(iccha-sethi): updated_at must be explicitly set in case
            #                   only ImageProperty table was modifited
            values['updated_at'] = timeutils.utcnow()

        if config_file_id:
            query = session.query(models.ConfigFile).filter_by(
                id=config_file_id).filter_by(deleted=False)

            # Validate fields for Config_files table. This is similar to what is done
            # for the query result update except that we need to do it prior
            # in this case.
            # TODO(dosaboy): replace this with a dict comprehension once py26
            #                support is deprecated.
            keys = values.keys()
            for k in keys:
                if k not in config_file_ref.to_dict():
                    del values[k]
            updated = query.update(values, synchronize_session='fetch')

            if not updated:
                msg = (_('update config_file_id %(config_file_id)s failed') %
                       {'config_file_id': config_file_id})
                raise exception.Conflict(msg)

            config_file_ref = _config_file_get(
                context, config_file_id, session=session)
        else:
            config_file_ref.update(values)
            _update_values(config_file_ref, values)
            try:
                config_file_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("Config_file ID %s already exists!"
                                          % values['id'])

    return config_file_get(context, config_file_ref.id)


@retry
def _config_file_get(context, config_file_id, session=None, force_show_deleted=False):
    """Get an config_file or raise if it does not exist."""
    _check_config_file_id(config_file_id)
    session = session or get_session()

    try:
        query = session.query(models.ConfigFile).filter_by(
            id=config_file_id).filter_by(deleted=False)

        # filter out deleted items if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)

        config_file = query.one()

    except sa_orm.exc.NoResultFound:
        msg = "No config_file found with ID %s" % config_file_id
        LOG.debug(msg)
        raise exception.NotFound(msg)

    return config_file


def config_file_get(context, config_file_id, session=None, force_show_deleted=False):
    config_file = _config_file_get(context, config_file_id, session=session,
                                   force_show_deleted=force_show_deleted)
    return config_file


def config_file_add(context, values):
    """Add an config_file from the values dictionary."""
    return _config_file_update(context, values, None)


@retry
def config_file_destroy(context, config_file_id):
    """Destroy the config_file or raise if it does not exist."""
    session = get_session()
    configs = _config_get_by_config_file_id(context, config_file_id,
                                            session=session)
    for config in configs:
        config_items = _config_item_set_get_by_config_id(context, config.id,
                                                         session=session)
        if config_items:
            msg = "config file '%s' is using" % (config_file_id)
            raise exception.DeleteConstrainted(msg)
    for config in configs:
        config_destroy(context, config.id)

    with session.begin():
        config_file_ref = _config_file_get(context, config_file_id,
                                           session=session)
        config_file_ref.delete(session=session)

    return config_file_ref


def config_file_update(context, config_file_id, values):
    """
    Set the given properties on an config_file and update it.

    :raises NotFound if config_file does not exist.
    """
    return _config_file_update(context, values, config_file_id)


@retry
def config_file_get_all(context, filters=None, marker=None, limit=None,
                        sort_key=None, sort_dir=None):
    """
    Get all config_files that match zero or more filters.

    :param filters: dict of filter keys and values. If a 'properties'
                    key is present, it is treated as a dict of key/value
                    filters on the config_file properties attribute
    :param marker: config_file id after which to start page
    :param limit: maximum number of config_files to return
    :param sort_key: list of config_file attributes by which results should be
    sorted
    :param sort_dir: directions in which results should be sorted (asc, desc)
    """
    sort_key = ['created_at'] if not sort_key else sort_key

    default_sort_dir = 'desc'

    if not sort_dir:
        sort_dir = [default_sort_dir] * len(sort_key)
    elif len(sort_dir) == 1:
        default_sort_dir = sort_dir[0]
        sort_dir *= len(sort_key)

    filters = filters or {}

    showing_deleted = 'changes-since' in filters or filters.get('deleted',
                                                                False)

    marker_config_file = None
    if marker is not None:
        marker_config_file = _config_file_get(context,
                                              marker,
                                              force_show_deleted=showing_deleted)

    for key in ['created_at', 'id']:
        if key not in sort_key:
            sort_key.append(key)
            sort_dir.append(default_sort_dir)

    session = get_session()

    query = session.query(models.ConfigFile).filter_by(deleted=showing_deleted)

    query = _paginate_query(query, models.ConfigFile, limit,
                            sort_key,
                            marker=marker_config_file,
                            sort_dir=None,
                            sort_dirs=sort_dir)

    config_files = []
    for config_file in query.all():
        config_file_dict = config_file.to_dict()
        config_files.append(config_file_dict)
    return config_files


def _check_config_set_id(config_set_id):
    """
    check if the given config_set id is valid before executing operations. For
    now, we only check its length. The original purpose of this method is
    wrapping the different behaviors between MySql and DB2 when the config_set id
    length is longer than the defined length in database model.
    :param config_set_id: The id of the config_set we want to check
    :return: Raise NoFound exception if given config_set id is invalid
    """
    if (config_set_id and
            len(config_set_id) > models.ConfigSet.id.property.columns[0].type.length):
        raise exception.NotFound()


@retry
@utils.no_4byte_params
def _config_set_update(context, values, config_set_id=None):
    """
    Used internally by config_set_add and config_set_update

    :param context: Request context
    :param values: A dict of attributes to set
    :param config_set_id: If None, create the config_set, otherwise, find and update it
    """
    # NOTE(jbresnah) values is altered in this so a copy is needed
    values = values.copy()

    session = get_session()
    with session.begin():
        if config_set_id:
            config_set_ref = _config_set_get(
                context, config_set_id, session=session)
        else:
            config_set_ref = models.ConfigSet()
            # if config_set_ref.id is None:
            #    config_set_ref.id = str(uuid.uuid4())
        if config_set_id:
            # Don't drop created_at if we're passing it in...
            _drop_protected_attrs(models.ConfigSet, values)
            # NOTE(iccha-sethi): updated_at must be explicitly set in case
            #                   only ImageProperty table was modifited
            values['updated_at'] = timeutils.utcnow()

        if config_set_id:
            query = session.query(models.ConfigSet).filter_by(
                id=config_set_id).filter_by(deleted=False)

            # Validate fields for config_sets table. This is similar to
            # what is done for the query result update except that we need to
            # do it prior in this case.
            # TODO(dosaboy): replace this with a dict comprehension once py26
            #                support is deprecated.
            keys = values.keys()
            for k in keys:
                if k not in config_set_ref.to_dict():
                    del values[k]
            updated = query.update(values, synchronize_session='fetch')

            if not updated:
                msg = (_('update config_file_id %(config_set_id)s failed') %
                       {'config_set_id': config_set_id})
                raise exception.Conflict(msg)

            config_set_ref = _config_set_get(
                context, config_set_id, session=session)
        else:
            config_set_ref.update(values)
            _update_values(config_set_ref, values)
            try:
                config_set_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("Config_set ID %s already exists!"
                                          % values['id'])

    return config_set_get(context, config_set_ref.id)


@retry
def _config_set_get(context, config_set_id, session=None,
                    force_show_deleted=False):
    """Get an config_set or raise if it does not exist."""
    _check_config_set_id(config_set_id)
    session = session or get_session()

    try:
        query = session.query(models.ConfigSet).filter_by(
            id=config_set_id).filter_by(deleted=False)

        # filter out deleted items if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)

        config_set = query.one()

    except sa_orm.exc.NoResultFound:
        msg = "No config_set found with ID %s" % config_set_id
        LOG.info(msg)
        raise exception.NotFound(msg)

    return config_set


def config_set_get(context, config_set_id, session=None,
                   force_show_deleted=False):
    config_set = _config_set_get(context, config_set_id, session=session,
                                 force_show_deleted=force_show_deleted)
    return config_set


def config_set_add(context, values):
    """Add an config_set from the values dictionary."""
    return _config_set_update(context, values)


@retry
def _config_item_set_get_by_config_id(context, config_id, session=None,
                                      force_show_deleted=False):
    """Get an config_set or raise if it does not exist."""
    _check_config_id(config_id)
    session = session or get_session()

    try:
        query = session.query(models.ConfigSetItem).filter_by(
            config_id=config_id).filter_by(deleted=False)

        # filter out deleted items if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)

        config_items = query.all()

    except sa_orm.exc.NoResultFound:
        msg = "No config_set found with ID %s" % config_id
        LOG.debug(msg)
        raise exception.NotFound(msg)

    return config_items


@retry
def _config_item_get_by_config_set_id(context, config_set_id, session=None,
                                      force_show_deleted=False):
    """Get an config or raise if it does not exist."""
    _check_config_set_id(config_set_id)
    session = session or get_session()

    try:
        query = session.query(models.ConfigSetItem).filter_by(
            config_set_id=config_set_id).filter_by(deleted=False)

        # filter out deleted items if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)

        config_items = query.all()

    except sa_orm.exc.NoResultFound:
        msg = "No config_item found with ID %s" % config_set_id
        LOG.debug(msg)
        raise exception.NotFound(msg)

    return config_items


@retry
def config_set_destroy(context, config_set_id):
    """Destroy the config_set or raise if it does not exist."""
    update_hwinfo_change(context)
    session = get_session()
    with session.begin():
        _config_set_destroy(context, session, config_set_id)


def _config_set_destroy(context, session, config_set_id):
    config_set_ref = _config_set_get(context,
                                     config_set_id,
                                     session=session)
    query_role = session.query(models.Host).filter_by(
        config_set_id=config_set_id).filter_by(deleted=False)
    if query_role.all():
        msg = "config_set %s is being used by other host" % config_set_id
        raise exception.Forbidden(msg)
    query_role = session.query(models.Role).filter_by(
        config_set_id=config_set_id).filter_by(deleted=False)
    if query_role.all():
        msg = "config_set %s is being used by other role" % config_set_id
        raise exception.Forbidden(msg)

    config_set_ref.delete(session=session)

    config_item_refs =\
        _config_item_get_by_config_set_id(context,
                                          config_set_id,
                                          session=session)
    for config_item_ref in config_item_refs:
        config_id = config_item_ref.config_id
        config_item_ref.delete(session=session)
        if not _config_item_set_get_by_config_id(context,
                                                 config_id,
                                                 session=session):
            config_ref = _config_get(context,
                                     config_id,
                                     session=session)
            config_ref.delete(session=session)

    return config_set_ref


def config_set_update(context, config_set_id, values):
    """
    Set the given properties on an config_set and update it.

    :raises NotFound if config_set does not exist.
    """
    return _config_set_update(context, values, config_set_id)


@retry
def config_set_get_all(context, filters=None, marker=None, limit=None,
                       sort_key=None, sort_dir=None):
    """
    Get all config_sets that match zero or more filters.

    :param filters: dict of filter keys and values. If a 'properties'
                    key is present, it is treated as a dict of key/value
                    filters on the config_set properties attribute
    :param marker: config_set id after which to start page
    :param limit: maximum number of config_sets to return
    :param sort_key: list of config_set attributes by which results should be
    sorted
    :param sort_dir: directions in which results should be sorted (asc, desc)
    """
    sort_key = ['created_at'] if not sort_key else sort_key

    default_sort_dir = 'desc'

    if not sort_dir:
        sort_dir = [default_sort_dir] * len(sort_key)
    elif len(sort_dir) == 1:
        default_sort_dir = sort_dir[0]
        sort_dir *= len(sort_key)

    filters = filters or {}

    showing_deleted = 'changes-since' in filters or filters.get('deleted',
                                                                False)

    marker_config_set = None
    if marker is not None:
        marker_config_set = _config_set_get(context,
                                            marker,
                                            force_show_deleted=showing_deleted)

    for key in ['created_at', 'id']:
        if key not in sort_key:
            sort_key.append(key)
            sort_dir.append(default_sort_dir)

    session = get_session()

    query = session.query(models.ConfigSet).filter_by(deleted=showing_deleted)

    query = _paginate_query(query, models.ConfigSet, limit,
                            sort_key,
                            marker=marker_config_set,
                            sort_dir=None,
                            sort_dirs=sort_dir)

    config_sets = []
    for config_set in query.all():
        config_set_dict = config_set.to_dict()
        config_sets.append(config_set_dict)
    return config_sets


def _check_config_id(config_id):
    """
    check if the given config id is valid before executing operations. For
    now, we only check its length. The original purpose of this method is
    wrapping the different behaviors between MySql and DB2 when the config id
    length is longer than the defined length in database model.
    :param config_id: The id of the config we want to check
    :return: Raise NoFound exception if given config id is invalid
    """
    if (config_id and
            len(config_id) > models.Config.id.property.columns[0].type.length):
        raise exception.NotFound()


@retry
@utils.no_4byte_params
def _config_update(context, values, config_id):
    """
    Used internally by config_add and config_update

    :param context: Request context
    :param values: A dict of attributes to set
    :param config_id: If None, create the config, otherwise, find and update it
    """
    # NOTE(jbresnah) values is altered in this so a copy is needed
    values = values.copy()

    config_item_values = dict()

    session = get_session()

    with session.begin():
        if config_id:
            config_ref = _config_get(context, config_id, session=session)
        else:
            config_ref = models.Config()
            config_item_ref = models.ConfigSetItem()
            # if config_ref.id is None:
            #    config_ref.id = str(uuid.uuid4())
        if config_id:
            if 'config_set_id' in values:
                config_item_values['config_set_id'] = str(
                    values['config_set_id'])

            # Don't drop created_at if we're passing it in...
            _drop_protected_attrs(models.Config, values)
            # NOTE(iccha-sethi): updated_at must be explicitly set in case
            #                   only ImageProperty table was modifited
            values['updated_at'] = timeutils.utcnow()

        if config_id:
            query = session.query(models.Config).filter_by(
                id=config_id).filter_by(deleted=False)

            # Validate fields for configs table. This is similar to what is done
            # for the query result update except that we need to do it prior
            # in this case.
            # TODO(dosaboy): replace this with a dict comprehension once py26
            #                support is deprecated.
            keys = values.keys()
            for k in keys:
                if k not in config_ref.to_dict():
                    del values[k]
            updated = query.update(values, synchronize_session='fetch')

            if 'config_set_id' in config_item_values:
                session = get_session()
                _drop_protected_attrs(models.ConfigSetItem, config_item_values)
                query = session.query(models.ConfigSetItem).filter_by(
                    config_id=config_id).filter_by(deleted=False)
                query.update(config_item_values, synchronize_session='fetch')

            if not updated:
                msg = (_('update config_id %(config_id)s failed') %
                       {'config_id': config_id})
                raise exception.Conflict(msg)

            config_ref = _config_get(context, config_id, session=session)

        else:
            config_ref.update(values)

            _update_values(config_ref, values)
            try:

                config_ref.save(session=session)

            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("Config ID %s already exists!"
                                          % values['id'])

            if 'config_set_id' in values:
                config_item_values['config_id'] = config_ref.id
                config_item_values['config_set_id'] = str(
                    values['config_set_id'])
                _update_values(config_item_ref, config_item_values)
                config_item_ref.save(session=session)

    return config_get(context, config_ref.id)


@retry
def _config_get(context, config_id, session=None, force_show_deleted=False):
    """Get an config or raise if it does not exist."""
    _check_config_id(config_id)
    session = session or get_session()

    try:
        query = session.query(models.Config).filter_by(
            id=config_id).filter_by(deleted=False)

        # filter out deleted items if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)

        config = query.one()

    except sa_orm.exc.NoResultFound:
        msg = "No config found with ID %s" % config_id
        LOG.debug(msg)
        raise exception.NotFound(msg)

    return config


@retry
def _config_get_by_config_file_id(context, config_file_id, session=None, force_show_deleted=False):
    """Get an config or raise if it does not exist."""
    _check_config_file_id(config_file_id)
    session = session or get_session()

    try:
        query = session.query(models.Config).filter_by(
            config_file_id=config_file_id).filter_by(deleted=False)

        # filter out deleted items if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)

        configs = query.all()

    except sa_orm.exc.NoResultFound:
        msg = "No config found with ID %s" % config_file_id
        LOG.debug(msg)
        raise exception.NotFound(msg)

    return configs


@retry
def _config_item_get_by_config_id(config_id, session=None):
    """Get an config or raise if it does not exist."""
    _check_config_id(config_id)
    try:
        query = session.query(models.ConfigSetItem).filter_by(
            config_id=config_id).filter_by(deleted=False)
        config_items = query.all()

    except sa_orm.exc.NoResultFound:
        msg = "No config found with ID %s" % config_id
        LOG.debug(msg)
        raise exception.NotFound(msg)

    return config_items


def config_get(context, config_id, session=None, force_show_deleted=False):
    config = _config_get(context, config_id, session=session,
                         force_show_deleted=force_show_deleted)
    return config


@retry
@utils.no_4byte_params
def update_config_by_role_hosts(context, values):
    if not values:
        LOG.error("FUN:update_config_by_role_hosts, config_set datas is NULL.")

    session = get_session()
    with session.begin():
        for value in values:
            if not value.get('config', None):
                continue
            configs = value['config']

            for config in configs:
                if not config.get('id', None):
                    continue

                id = config['id']
                config['updated_at'] = timeutils.utcnow()
                config_ref = _config_get(context, id, session)
                if not config_ref:
                    continue

                config_ref.update(config)
                _update_values(config_ref, config)

    return {'configs': values}


def config_add(context, values):
    """Add an config from the values dictionary."""
    return _config_update(context, values, None)


@retry
def config_destroy(context, config_id):
    """Destroy the config or raise if it does not exist."""
    session = get_session()
    with session.begin():
        config_ref = _config_get(context, config_id, session=session)
        # config_file_id=config_ref.config_file_id
        config_item_refs = _config_item_get_by_config_id(
            config_id, session=session)
        for config_item_ref in config_item_refs:
            config_item_ref.delete(session=session)
        config_ref.delete(session=session)

        return config_ref


def config_update(context, config_id, values):
    """
    Set the given properties on an config and update it.

    :raises NotFound if config does not exist.
    """
    return _config_update(context, values, config_id)


@retry
def config_get_all(context, filters=None, marker=None, limit=None,
                   sort_key=None, sort_dir=None):
    """
    Get all configs that match zero or more filters.

    :param filters: dict of filter keys and values. If a 'properties'
                    key is present, it is treated as a dict of key/value
                    filters on the config properties attribute
    :param marker: config id after which to start page
    :param limit: maximum number of configs to return
    :param sort_key: list of config attributes by which results should be
    sorted
    :param sort_dir: directions in which results should be sorted (asc, desc)
    """
    sort_key = ['created_at'] if not sort_key else sort_key

    default_sort_dir = 'desc'

    if not sort_dir:
        sort_dir = [default_sort_dir] * len(sort_key)
    elif len(sort_dir) == 1:
        default_sort_dir = sort_dir[0]
        sort_dir *= len(sort_key)

    filters = filters or {}

    showing_deleted = 'changes-since' in filters or filters.get('deleted',
                                                                False)

    marker_config = None
    if marker is not None:
        marker_config = _config_get(context,
                                    marker,
                                    force_show_deleted=showing_deleted)

    for key in ['created_at', 'id']:
        if key not in sort_key:
            sort_key.append(key)
            sort_dir.append(default_sort_dir)

    session = get_session()

    query = session.query(models.Config).filter_by(deleted=showing_deleted)

    query = _paginate_query(query, models.Config, limit,
                            sort_key,
                            marker=marker_config,
                            sort_dir=None,
                            sort_dirs=sort_dir)

    configs = []
    for config in query.all():
        config_dict = config.to_dict()
        configs.append(config_dict)
    return configs


def network_get(context, network_id, session=None, force_show_deleted=False):
    Network = _network_get(context, network_id, session=session,
                           force_show_deleted=force_show_deleted)
    return Network


def network_add(context, values):
    """Add an cluster from the values dictionary."""
    return _network_update(context, values, None)


def network_update(context, network_id, values):
    """
    Set the given properties on an cluster and update it.

    :raises NotFound if cluster does not exist.
    """
    return _network_update(context, values, network_id)


@retry
def network_destroy(context, network_id):
    """Destroy the project or raise if it does not exist."""
    session = get_session()
    with session.begin():
        network_ref = _network_get(context, network_id, session=session)
        assign_networks = _get_assigned_networks_by_networks_id(
            [network_id], session=session)
        if assign_networks:
            msg = "network %s is in used, it couldn't be deleted" % network_id
            raise exception.DeleteConstrainted(msg)
        else:
            delete_network_ip_range(context, network_id, session=session)
            network_ref.update({'deleted': True})
            vip_delete(context, network_id=network_id, session=session)
            delete_cluster_network_with_network_id(context, network_id,
                                                   session=session)
    return network_ref


def get_assigned_networks_by_network_id(context, network_id,
                                        session=None,
                                        force_show_deleted=False):
    # get the assign networks by network id
    assign_networks = \
        _get_assigned_networks_by_networks_id([network_id], session=session)
    return assign_networks


@retry
def delete_network_ip_range(context, network_id, session=None):
    if session:
        querry = session.query(models.IpRange).filter_by(
            network_id=network_id).filter_by(deleted=False)
        ip_ranges = querry.all()
        for ip_range in ip_ranges:
            ip_range.update({'deleted': True})
    else:
        session = get_session()
        with session.begin():
            querry = session.query(models.IpRange).filter_by(
                network_id=network_id).filter_by(deleted=False)
            ip_ranges = querry.all()
            for ip_range in ip_ranges:
                ip_range.delete(session=session)


@retry
def get_network_ip_range(context, network_id):
    ip_ranges = get_network_ip_ranges(context, network_id)
    ip_ranges_sorted = sort_ip_ranges_by_cidr(ip_ranges)
    return ip_ranges_sorted


@retry
def _get_network_ip_ranges(filter):
    session = get_session()
    filter['deleted'] = False
    query_ip_ranges = None
    with session.begin():
        query_ip_ranges = session.query(
            models.IpRange).filter_by(**filter).all()
    return query_ip_ranges


def get_network_ip_ranges(context, network_id):
    filter = {'network_id': network_id}
    query_ip_ranges = _get_network_ip_ranges(filter)
    ip_range_list = []
    if query_ip_ranges:
        for ip_range in query_ip_ranges:
            ip_range_list.append(ip_range.to_dict())

    return ip_range_list


def config_ip_ranges(ip_ranges):
    ip_range_list = []
    for ip_range in ip_ranges:
        ip_range_dict = {}
        if ip_range['start']:
            ip_range_dict['start'] = ip_range['start']
        else:
            ip_range_dict['start'] = ''
        if ip_range['end']:
            ip_range_dict['end'] = ip_range['end']
        else:
            ip_range_dict['end'] = ''
        if ip_range['cidr']:
            ip_range_dict['cidr'] = ip_range['cidr']
        else:
            ip_range_dict['cidr'] = ''
        if ip_range['gateway']:
            ip_range_dict['gateway'] = ip_range['gateway']
        else:
            ip_range_dict['gateway'] = ''
        if ip_range['vlan_id']:
            ip_range_dict['vlan_id'] = ip_range['vlan_id']
        else:
            ip_range_dict['vlan_id'] = ''
        if 'used_ips' in ip_range:
            ip_range_dict['used_ips'] = \
                ip_range['used_ips'] or '[]'
        else:
            ip_range_dict['used_ips'] = '[]'
        ip_range_list.append(ip_range_dict)
    return ip_range_list


@retry
def ip_range_get_all(column, filters=None):
    session = get_session()

    columns = [c.strip() for c in column.split(',')]
    if 'id' not in columns:
        columns.append('id')

    filters = filters or {}
    filters['deleted'] = filters.get('deleted', False)
    query_ip_ranges = session.query(models.IpRange).filter_by(**filters).all()

    ip_ranges = []
    for ip_range in query_ip_ranges:
        ip_range_dict = {}
        for key in columns:
            ip_range_dict[key] = getattr(ip_range, key, '')
        ip_ranges.append(ip_range_dict)
    return ip_ranges


def get_all_networks(context):
    """
    Get all networks which is not template.
    """
    return get_networks_by_filter(context)


@retry
def get_networks_by_filter(context, filter={}):
    """
    Get all networks which is not template.
    """
    session = get_session()
    filter['deleted'] = False
    query_networks = \
        session.query(models.Network).filter_by(**filter).all()
    networks = []
    for network in query_networks:
        if network.type == 'template':
            continue
        ip_range_list = []
        network_dict = network.to_dict()
        ip_ranges = get_network_ip_range(context, network_dict['id'])
        ip_range_list = config_ip_ranges(ip_ranges)
        network_dict['ip_ranges'] = ip_range_list
        networks.append(network_dict)
    return networks


@retry
def network_get_all(context, cluster_id=None, filters=None,
                    marker=None, limit=None, sort_key=None,
                    sort_dir=None):
    """
    Get all hosts that match zero or more filters.

    :param filters: dict of filter keys and values. If a 'properties'
                    key is present, it is treated as a dict of key/value
                    filters on the host properties attribute
    :param marker: host id after which to start page
    :param limit: maximum number of hosts to return
    :param sort_key: list of host attributes by which results should be sorted
    :param sort_dir: directions in which results should be sorted (asc, desc)
    """
    sort_key = ['created_at'] if not sort_key else sort_key

    default_sort_dir = 'desc'

    if not sort_dir:
        sort_dir = [default_sort_dir] * len(sort_key)
    elif len(sort_dir) == 1:
        default_sort_dir = sort_dir[0]
        sort_dir *= len(sort_key)

    filters = filters or {}

    if 'cluster_id' in filters:
        cluster_id = filters['cluster_id']

    showing_deleted = 'changes-since' in filters or filters.get('deleted',
                                                                False)

    marker_network = None
    if marker is not None:
        marker_network = _network_get(context, marker, cluster_id,
                                      force_show_deleted=showing_deleted)

    for key in ['created_at', 'id']:
        if key not in sort_key:
            sort_key.append(key)
            sort_dir.append(default_sort_dir)

    session = get_session()

    if operator.eq(cluster_id, "template"):
        query = session.query(models.Network).filter_by(type="template").\
            filter_by(deleted=False).all()
        return [phynet_name.name for phynet_name in query]
    elif filters.get('type'):
        query = session.query(models.Network).\
            filter_by(type=filters['type']).\
            filter_by(deleted=showing_deleted)
    else:
        query = session.query(models.Network). \
            filter_by(deleted=showing_deleted)

    query = _paginate_query(query, models.Network, limit,
                            sort_key,
                            marker=marker_network,
                            sort_dir=None,
                            sort_dirs=sort_dir)
    networks_meta = query.all()
    networks = []
    if cluster_id:
        cluster_networks_id = get_cluster_network(context, cluster_id)
    for network in networks_meta:
        if not network['cluster_id'] and network['type'] == 'template':
            continue
        if cluster_id and network.id not in cluster_networks_id:
            continue
        if cluster_id:
            # network['cluster_id'] = \
            #     get_network_clusters_id(context, network.id)
            network['cluster_id'] = cluster_id
        ip_range_list = []
        ip_ranges = get_network_ip_range(context, network['id'])
        ip_range_list = config_ip_ranges(ip_ranges)
        network['ip_ranges'] = ip_range_list
        network_dict = network.to_dict()
        networks.append(network_dict)
    return networks


def _check_network_id(network_id):
    """
    check if the given project id is valid before executing operations. For
    now, we only check its length. The original purpose of this method is
    wrapping the different behaviors between MySql and DB2 when the project id
    length is longer than the defined length in database model.
    :param network_id: The id of the project we want to check
    :return: Raise NoFound exception if given project id is invalid
    """
    if (network_id and
            len(network_id) > models.Network.id.property.columns[0].type.length):
        raise exception.NotFound()


@retry
@utils.no_4byte_params
def update_phyname_of_network(context, network_phyname_set):
    """
    Update phynet_name segment in network table.
    :param context: data for context
    :param network_phyname_set: Like {'network_id':pyhnet_name}
    :return:
    """
    if not context or not network_phyname_set:
        raise exception.Invalid(
            "Fun:update_phyname_of_network, input params invalid.")

    session = get_session()
    with session.begin():
        for k, v in network_phyname_set.items():
            query = session.query(models.Network). \
                filter_by(id=k). \
                filter_by(name=v[0]).filter_by(deleted=False)

            if query and query.first():
                query.update(
                    {'updated_at': timeutils.utcnow(),
                     'physnet_name': "physnet_" + v[1]}
                )


def check_assigned_ip_in_ip_range(assigned_ip_list, ip_range_list):
    if not assigned_ip_list:
        return
    if assigned_ip_list and not ip_range_list:
        msg = 'IP %s was in use, but not in new IP range: %s.' % (
              assigned_ip_list, ip_range_list)
        LOG.error(msg)
        raise exception.Forbidden(msg)
    assigned_ips = copy.deepcopy(assigned_ip_list)
    ip_ranges = copy.deepcopy(ip_range_list)
    ip_list = [ip for ip in assigned_ips if ip]
    for ip in ip_list:
        flag = False
        for ip_range in ip_ranges:
            if is_in_ip_range(ip, ip_range):
                flag = True
                break
        if not flag:
            range_str = ['--'.join(r.values()) for r in ip_ranges]
            range_str = ','.join(range_str)
            msg = '%s was in use, but not in new IP range: %s.' % (
                ip, range_str)
            LOG.error(msg)
            raise exception.Forbidden(msg)


@retry
def get_ip_of_ssh_discover_host(session):
    host_filter = [models.HostInterface.deleted == undeleted_flag,
                   models.DiscoverHost.deleted == undeleted_flag,
                   models.HostInterface.ip == models.DiscoverHost.ip]
    query = session.query(models.HostInterface, models.DiscoverHost).\
        filter(sa_sql.and_(*host_filter))

    ssh_host_ip_list = []
    for item in query.all():
        ip_query_sql = "select ip from host_interfaces where "\
                       "host_interfaces.host_id='%s' and is_vf=%s" % (
                           item.HostInterface.host_id, _SQL_BOOL_VALUE['0'])
        ip_query_result = session.execute(ip_query_sql).fetchall()
        ip_query_list = [item[0] for item in ip_query_result if item[0]]
        ssh_host_ip_list.extend(ip_query_list)
    return set(ssh_host_ip_list)


@retry
def _get_role_float_ip(session):
    roles = session.query(models.Role).filter_by(deleted=False).all()
    float_ip_lists = [[role.vip, role.db_vip, role.glance_vip]
                      for role in roles]
    return [ip for float_ip_list in float_ip_lists
            for ip in float_ip_list if ip]


@retry
def get_tecs_cluster_id(session=None):
    session = session or get_session()
    query_clusters = session.query(models.Cluster).filter_by(deleted=False)
    clusters_meta = query_clusters.all()
    cluster_id1 = None
    cluster_id2 = None
    for cluster_meta in clusters_meta:
        if cluster_meta.type == 'TECS':
            cluster_id1 = cluster_meta.id
        elif not cluster_meta.type:
            cluster_id2 = cluster_meta.id
    tecs_cluster_id = cluster_id1 or cluster_id2
    return tecs_cluster_id


@retry
@utils.no_4byte_params
def _network_update(context, values, network_id):
    """
    Used internally by network_add and project_update

    :param context: Request context
    :param values: A dict of attributes to set
    :param network_id: If None, create the network, otherwise, find and update
     it
    """
    # NOTE(jbresnah) values is altered in this so a copy is needed
    values = copy.deepcopy(values)
    _check_ip_ranges(values)

    session = get_session()
    dataplane_int_keys = ['vlan_start', 'vlan_end', 'gre_id_start',
                          'gre_id_end', 'svlan_start', 'svlan_end']
    # it will be error because of None for vlan_start and vlan_end
    for key in dataplane_int_keys:
        if (key in values and (values[key] is None or
                               values[key] in ['none', 'None'])):
            values.pop(key)
    with session.begin():
        if network_id:
            cluster_networks_ref = models.ClusterNetwork()
            network_ref = _network_get(context, network_id, session=session)
            # Don't drop created_at if we're passing it in...
            _drop_protected_attrs(models.Network, values)
            # NOTE(iccha-sethi): updated_at must be explicitly set in case
            #                   only ImageProperty table was modifited
            values['updated_at'] = timeutils.utcnow()

            network_cluster_values = {}
            network_clusters_id = get_network_clusters_id(
                context, network_id, session=session)
            if (values.get('cluster_id', None) and
                    not values['cluster_id'] in network_clusters_id):
                network_cluster_values['network_id'] = network_id
                network_cluster_values['cluster_id'] = values['cluster_id']
                # cluster_networks_ref.update(network_cluster_values)
                _update_values(cluster_networks_ref, network_cluster_values)
                cluster_networks_ref.save(session=session)
            if values.get('cluster_id', None):
                sync_add_storage_data_to_tecs(context,
                                              values['cluster_id'],
                                              network_id,
                                              values,
                                              session=session)

            query = session.query(models.Network).filter_by(
                id=network_id).filter_by(deleted=False)

            # check ip_ranges and sync update ip_version
            ip_version = utils.get_ip_version_from_ip_ranges(
                values.get('ip_ranges'))
            if ip_version:
                values.update({'ip_version': ip_version})

            # TODO(dosaboy): replace this with a dict comprehension once py26
            #                support is deprecated.
            if "ip_ranges" in values:
                ip_ranges = []
                if not isinstance(values['ip_ranges'], list):
                    ip_ranges = eval(values['ip_ranges'])
                else:
                    ip_ranges = values['ip_ranges']
                old_ip_ranges = get_network_ip_ranges(context, network_id)
                if utils.is_ip_ranges_changed(ip_ranges, old_ip_ranges):
                    network_type = network_ref.network_type
                    if network_type != 'DEPLOYMENT':
                        is_cidr_changed = \
                            utils.is_ip_ranges_cidr_changed(ip_ranges,
                                                            old_ip_ranges)
                        # when cidr change, don't check same networks used ip
                        used_ip_list = get_network_assigned_ips(
                            network_id, is_cidr_changed, session)
                        check_assigned_ip_in_ip_range(used_ip_list,
                                                      ip_ranges)
                    delete_network_ip_range(context, network_id)
                    for ip_range in ip_ranges:
                        ip_range_ref = models.IpRange()
                        for key in utils.IP_RANGE_KEY:
                            if key == 'used_ips':
                                ip_range_ref[key] = ip_range.get(key) or '[]'
                            else:
                                ip_range_ref[key] = ip_range.get(key) or ''
                        ip_range_ref.network_id = network_ref.id
                        ip_range_ref.save(session=session)
                    del values['ip_ranges']
                else:
                    values.pop('ip_ranges')
            keys = list(values.keys())
            for k in keys:
                if k not in network_ref.to_dict():
                    del values[k]
                if k == 'cluster_id':
                    del values[k]
            updated = query.update(values, synchronize_session='fetch')

            if not updated:
                msg = (_('update network_id %(network_id)s failed') %
                       {'network_id': network_id})
                raise exception.Conflict(msg)
        else:
            network_ref = _network_add(context, values, session)

    return _network_get(context, network_ref.id)


def _check_ip_ranges(values):
    if 'ip_ranges' in values:
        if not isinstance(values['ip_ranges'], list):
            ip_ranges = eval(values['ip_ranges'])
        else:
            ip_ranges = values['ip_ranges']
        for ip_range in ip_ranges:
            netmask = ''
            if ip_range.get('cidr'):
                ip_range['cidr'] = \
                    utils.cidr_convert_to_right_format(ip_range['cidr'])
                netmask = utils.cidr_to_netmask(ip_range['cidr'])
            if ip_range.get('start') and ip_range.get('end'):
                ip_range['start'] = \
                    utils.validate_ip_addr(ip_range['start'], netmask)
                ip_range['end'] = \
                    utils.validate_ip_addr(ip_range['end'], netmask)
            if ip_range.get('gateway'):
                ip_range['gateway'] = \
                    utils.validate_ip_addr(ip_range['gateway'], netmask)


@retry
def _network_add(context, values, session=None):
    session = session or get_session()
    cluster_networks_ref = models.ClusterNetwork()
    network_ref = models.Network()
    # tecs_cluster_id = get_tecs_cluster_id(session)
    # if tecs_cluster_id:
    #    values['cluster_id'] = tecs_cluster_id
    # check ip_ranges and sync update ip_version
    ip_version = utils.get_ip_version_from_ip_ranges(
        values.get('ip_ranges'))
    if ip_version:
        values.update({'ip_version': ip_version})
    network_ref.update(values)
    _update_values(network_ref, values)
    try:
        network_ref.save(session=session)
    except db_exception.DBDuplicateEntry:
        raise exception.Duplicate("network ID %s already exists!"
                                  % values['id'])
    network_cluster_values = {}
    network_clusters_id = get_network_clusters_id(
        context, network_ref.id, session=session)
    if (values.get('cluster_id', None) and
            not values['cluster_id'] in network_clusters_id):
        network_cluster_values['network_id'] = network_ref.id
        network_cluster_values['cluster_id'] = values['cluster_id']
        # cluster_networks_ref.update(network_cluster_values)
        _update_values(cluster_networks_ref, network_cluster_values)
        cluster_networks_ref.save(session=session)
        sync_add_storage_data_to_tecs(context,
                                      values['cluster_id'],
                                      network_ref.id,
                                      values,
                                      session=session)
    if "ip_ranges" in values:
        if not isinstance(values['ip_ranges'], list):
            ip_ranges_tmp = eval(values['ip_ranges'])
        else:
            ip_ranges_tmp = values['ip_ranges']
        for ip_range in ip_ranges_tmp:
            try:
                ip_ranges_values = dict()
                if ip_range.get('start') and ip_range.get('end'):
                    ip_ranges_values['start'] = ip_range['start']
                    ip_ranges_values['end'] = ip_range['end']
                if ip_range.get('cidr'):
                    ip_ranges_values['cidr'] = ip_range['cidr']
                if ip_range.get('gateway'):
                    ip_ranges_values['gateway'] = ip_range['gateway']
                if ip_range.get('vlan_id'):
                    ip_ranges_values['vlan_id'] = ip_range['vlan_id']
                if ip_range.get('used_ips'):
                    ip_ranges_values['used_ips'] = ip_range['used_ips']
                else:
                    ip_ranges_values['used_ips'] = '[]'
                ip_ranges_values['network_id'] = network_ref.id
                ip_range_ref = models.IpRange()
                ip_range_ref.update(ip_ranges_values)
                _update_values(ip_range_ref, ip_ranges_values)
                ip_range_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("ip range %s already exists!"
                                          % values['ip_ranges'])
    return network_ref


@retry
def sync_add_storage_data_to_tecs(context,
                                  cluster_id,
                                  network_id,
                                  network_meta,
                                  session=None):
    if not cluster_id or not network_id:
        msg = ("network_id and cluster_id must be given, "
               "when sync update stroage_data "
               "to tecs cluster in ceph cluster")
        LOG.error(msg)
        raise exception.Forbidden(msg)
    session = session or get_session()
    # CEPH independent deployment
    tecs_cluster_id = get_tecs_cluster_id(session)
    if not tecs_cluster_id:
        return
    cluster = _cluster_get(context, cluster_id, session=session)
    if (cluster['type'] == "CloveStorage" and
            network_meta.get('network_type') == "STORAGE_DATA"):
        tecs_cluster_networks = get_cluster_network(context,
                                                    tecs_cluster_id,
                                                    session=session)
        if network_id in tecs_cluster_networks:
            msg = ("storage_data: %s is in tecs and ceph clusters"
                   % network_meta.get('name'))
            LOG.info(msg)
            return
        network_cluster_values = {}
        cluster_networks_ref = models.ClusterNetwork()
        network_cluster_values.update({
            'network_id': network_id,
            'cluster_id': tecs_cluster_id})
        _update_values(cluster_networks_ref, network_cluster_values)
        cluster_networks_ref.save(session=session)


@retry
def simple_network_get(network_id,
                       session=None, force_show_deleted=False):
    if network_id:
        _check_network_id(network_id)
    else:
        msg = "No network_id given"
        LOG.error(msg)
        raise exception.NotFound(msg)
    session = session or get_session()
    try:
        query = session.query(models.Network).filter_by(
            id=network_id).filter_by(deleted=False)

        network = query.one()
    except sa_orm.exc.NoResultFound:
        msg = "No network found with ID %s" % network_id
        LOG.debug(msg)
        raise exception.NotFound(msg)
    return network


@retry
def _network_get(context, network_id, cluster_id=None,
                 session=None, force_show_deleted=False):
    """Get an network or raise if it does not exist."""
    session = session or get_session()
    network = simple_network_get(network_id,
                                 session=session,
                                 force_show_deleted=force_show_deleted)
    ip_range_list = []
    ip_ranges = get_network_ip_range(context, network['id'])
    ip_range_list = config_ip_ranges(ip_ranges)
    network['ip_ranges'] = ip_range_list
    return network


@retry
@utils.no_4byte_params
def update_config(session, config_flag, config_set_id,
                  query_set_item_list, config_interface_info):
    for config_set_item in query_set_item_list.all():
        query_config_info = session.query(models.Config).filter_by(
            id=config_set_item.config_id).filter_by(deleted=False)
        query_config_file_info = session.query(models.ConfigFile).filter_by(
            id=query_config_info.one().config_file_id).filter_by(deleted=False)
        if query_config_file_info.one().name == \
                config_interface_info['file-name'] and \
                config_interface_info['section'] == \
                query_config_info.one().section and \
                config_interface_info['key'] == \
                query_config_info.one().key:
            # config_interface_info.get('template_config_id') used for
            # openstack config function.
            # And value equal can avoid config items repeat in configs table.
            if (config_interface_info.get('template_config_id') or
                    config_interface_info['value'] ==
                    query_config_info.one().value):
                config_info = copy.deepcopy(config_interface_info)
                del config_info['file-name']
                config_info['config_version'] = \
                    query_config_info.one().config_version + 1
                query_config_info.one().update(config_info)
                config_flag = 1
                return config_flag
        else:
            continue
    return config_flag


@retry
def add_config(session, config_interface_info, config_set_id, config_file_id):
    config_set_value = dict()
    add_config = models.Config()
    config_info = copy.deepcopy(config_interface_info)
    del config_info['file-name']
    config_info['config_file_id'] = config_file_id
    config_info['config_version'] = 1
    config_info['running_version'] = 0
    add_config.update(config_info)
    _update_values(add_config, config_info)
    add_config.save(session=session)

    add_config_setitem = models.ConfigSetItem()
    config_set_value['config_set_id'] = config_set_id
    config_set_value['config_id'] = add_config.id
    config_set_value.update(config_set_value)
    _update_values(add_config_setitem, config_set_value)
    add_config_setitem.save(session=session)


@retry
def add_config_and_file(session, config_interface_info, config_set_id):
    query_config_file = session.query(models.ConfigFile).filter_by(
        name=config_interface_info['file-name']).filter_by(deleted=False)
    if query_config_file.all():
        config_file_id = query_config_file.one().id
    else:
        config_file_value = dict()
        add_config_file = models.ConfigFile()
        config_file_value['name'] = config_interface_info['file-name']
        config_file_value.update(config_file_value)
        _update_values(add_config_file, config_file_value)
        add_config_file.save(session=session)
        config_file_id = add_config_file.id

    add_config(session, config_interface_info, config_set_id, config_file_id)


@retry
def config_interface(context, config_interface):
    config_flag = 0
    config_info_list = []
    config_interface = config_interface.copy()

    if isinstance(config_interface['config'], list):
        config_items = config_interface['config']
    else:
        config_items = eval(config_interface['config'])

    session = get_session()
    with session.begin():
        if config_interface.get('role', None) and config_interface.get(
                'cluster', None):
            query_role_info = session.query(models.Role).filter_by(
                name=config_interface['role']).filter_by(
                cluster_id=config_interface['cluster']).filter_by(
                deleted=False)
            if query_role_info.one().config_set_id:
                config_set_id = query_role_info.one().config_set_id
            else:
                msg = "No config_set_id found with Role Name %s" % config_interface.role_name
                LOG.error(msg)
                raise exception.NotFound(msg)
        elif config_interface.get('host_id', None):
            query_host_ref = _host_get(context,
                                       config_interface['host_id'],
                                       session=session)
            if query_host_ref.config_set_id:
                config_set_id = query_host_ref.config_set_id
            else:
                # create config_set and get id
                config_set_value = {'name': config_interface['host_id'],
                                    'description': 'config set for host %s' %
                                                   config_interface['host_id']}
                config_set = _config_set_update(context, config_set_value)
                config_set_id = config_set['id']
                # add config_set_id to host
                host_meta = {'config_set_id': config_set_id}
                _host_update(context,
                             host_meta,
                             config_interface['host_id'])
        elif config_interface.get('config_set', None):
            config_set_id = config_interface.get('config_set', None)
        else:
            msg = "no way to add config"
            LOG.error(msg)
            raise exception.NotFound(msg)

        try:
            for config_interface_info in config_items:
                query_set_item_list = session.query(models.ConfigSetItem). \
                    filter_by(config_set_id=config_set_id). \
                    filter_by(deleted=False)
                if query_set_item_list.all():
                    config_exist = update_config(
                        session, config_flag, config_set_id,
                        query_set_item_list, config_interface_info)
                    if not config_exist:
                        query_config_file = session.query(models.ConfigFile). \
                            filter_by(
                                name=config_interface_info['file-name']). \
                            filter_by(deleted=False)
                        if query_config_file.all():
                            add_config(session, config_interface_info,
                                       config_set_id,
                                       query_config_file.one().id)
                        else:
                            add_config_and_file(
                                session, config_interface_info, config_set_id)
                else:
                    add_config_and_file(
                        session, config_interface_info, config_set_id)

        except sa_orm.exc.NoResultFound:
            msg = "No config_set found with ID %s" % config_set_id
            LOG.error(msg)
            raise exception.NotFound(msg)

    for config_interface_info in config_items:
        query_config_set_item_list = session.query(
            models.ConfigSetItem).filter_by(
            config_set_id=config_set_id).filter_by(deleted=False)
        if query_config_set_item_list.all():
            for config_set_item in query_config_set_item_list.all():
                query_config_info = session.query(models.Config).filter_by(
                    id=config_set_item.config_id).filter_by(deleted=False)
                query_config_file = session.query(
                    models.ConfigFile).filter_by(
                    id=query_config_info.one().config_file_id).filter_by(
                    deleted=False)
                if query_config_file.one().name == \
                        config_interface_info['file-name'] and \
                        config_interface_info['section'] == \
                        query_config_info.one().section and \
                        config_interface_info['key'] == \
                        query_config_info.one().key:
                    config_info = {}
                    config_info['id'] = query_config_info.one().id
                    config_info['file-name'] = \
                        config_interface_info['file-name']
                    config_info['section'] = \
                        query_config_info.one().section
                    config_info['key'] = query_config_info.one().key
                    config_info['value'] = query_config_info.one().value
                    config_info['description'] = \
                        query_config_info.one().description
                    config_info['config_version'] = \
                        query_config_info.one().config_version
                    config_info['running_version'] = \
                        query_config_info.one().running_version
                    config_info_list.append(config_info)

    return_config_info = {'cluster': config_interface.get('cluster', None),
                          'role': config_interface.get('role', None),
                          'config': config_info_list}
    return return_config_info


def _check_service_disk_id(service_disk_id):
    """
    check if the given project id is valid before executing operations. For
    now, we only check its length. The original purpose of this method is
    wrapping the different behaviors between MySql and DB2 when the project id
    length is longer than the defined length in database model.
    :param service_disk_id: The id of the project we want to check
    :return: Raise NoFound exception if given project id is invalid
    """
    if (service_disk_id and len(service_disk_id) >
            models.ServiceDisk.id.property.columns[0].type.length):
        raise exception.NotFound()


@retry
def _service_disk_get(context, service_disk_id=None, role_id=None,
                      marker=None, session=None, force_show_deleted=False):
    """Get an service_disk or raise if it does not exist."""
    if service_disk_id is not None:
        _check_service_disk_id(service_disk_id)
    session = session or get_session()

    try:
        if service_disk_id is not None:
            query = session.query(models.ServiceDisk).filter_by(
                id=service_disk_id).filter_by(deleted=False)
        elif role_id is not None:
            query = session.query(models.ServiceDisk).filter_by(
                role_id=role_id).filter_by(deleted=False)
        else:
            query = session.query(models.ServiceDisk).filter_by(deleted=False)
        # filter out deleted items if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)

        if service_disk_id is not None:
            service_disk = query.one()
        else:
            service_disk = query.all()
    except sa_orm.exc.NoResultFound:
        msg = "No service_disk found with ID %s" % service_disk_id
        LOG.debug(msg)
        raise exception.NotFound(msg)

    return service_disk


@retry
@utils.no_4byte_params
def _service_disk_update(context, values, service_disk_id):
    """
    Used internally by service_disk_add and project_update

    :param context: Request context
    :param values: A dict of attributes to set
    :param service_disk_id: If None, create the service_disk, otherwise,
    find and update it
    """

    # NOTE(jbresnah) values is altered in this so a copy is needed
    values = values.copy()
    session = get_session()
    with session.begin():
        if service_disk_id:
            # Don't drop created_at if we're passing it in...
            _drop_protected_attrs(models.ServiceDisk, values)
            # NOTE(iccha-sethi): updated_at must be explicitly set in case
            #                   only ImageProperty table was modifited
            values['updated_at'] = timeutils.utcnow()
            # Validate fields for projects table. This is similar to what
            # is done for the query result update except that we need to do
            # it prior in this case.
            # TODO(dosaboy): replace this with a dict comprehension once py26
            #                support is deprecated.
            query = session.query(models.ServiceDisk).filter_by(
                id=service_disk_id).filter_by(deleted=False)
            updated = query.update(values, synchronize_session='fetch')

            if not updated:
                msg = (_('update service_disk_id %(service_disk_id)s failed')
                       % {'service_disk_id': service_disk_id})
                raise exception.Conflict(msg)
        else:
            service_disk_ref = models.ServiceDisk()
            service_disk_ref.update(values)
            _update_values(service_disk_ref, values)
            try:
                service_disk_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("service_disk ID %s already exists!"
                                          % values['id'])

            service_disk_id = service_disk_ref.id
    return _service_disk_get(context, service_disk_id)


def service_disk_add(context, values):
    """Add an cluster from the values dictionary."""
    return _service_disk_update(context, values, None)


@retry
def service_disk_destroy(context, service_disk_id):
    """Destroy the service_disk or raise if it does not exist."""
    session = get_session()
    with session.begin():
        service_disk_ref = _service_disk_get(context, service_disk_id,
                                             session=session)
        service_disk_ref.delete(session=session)
    return service_disk_ref


@retry
def service_disk_update(context, service_disk_id, values):
    """
    Set the given properties on an cluster and update it.

    :raises NotFound if cluster does not exist.
    """
    return _service_disk_update(context, values, service_disk_id)


@retry
def service_disk_detail(context, service_disk_id):
    service_disk_ref = _service_disk_get(context, service_disk_id)
    return service_disk_ref


@retry
def service_disk_list(context, filters=None, **param):
    """
    Get all hosts that match zero or more filters.

    :param filters: dict of filter keys and values. If a 'properties'
                    key is present, it is treated as a dict of key/value
                    filters on the host properties attribute
    :param marker: host id after which to start page
    :param limit: maximum number of hosts to return
    :param sort_key: list of host attributes by which results should be sorted
    :param sort_dir: directions in which results should be sorted (asc, desc)
    """
    # sort_key = ['created_at'] if not sort_key else sort_key

    # default_sort_dir = 'desc'

    # if not sort_dir:
    #     sort_dir = [default_sort_dir] * len(sort_key)
    # elif len(sort_dir) == 1:
    #     default_sort_dir = sort_dir[0]
    #     sort_dir *= len(sort_key)

    filters = copy.deepcopy(filters) if filters else {}
    # showing_deleted = 'changes-since' in filters or filters.get('deleted',
    #                                                                False)

    role_id = None
    if 'role_id' in filters:
        role_id = filters.pop('role_id')

    service_disk_ref = _service_disk_get(context, role_id=role_id)
    return service_disk_ref


def _check_cinder_volume_id(cinder_volume_id):
    """
    check if the given project id is valid before executing operations. For
    now, we only check its length. The original purpose of this method is
    wrapping the different behaviors between MySql and DB2 when the project id
    length is longer than the defined length in database model.
    :param cinder_volume_id: The id of the project we want to check
    :return: Raise NoFound exception if given project id is invalid
    """
    if (cinder_volume_id and len(cinder_volume_id) > models.
            CinderVolume.id.property.columns[0].type.length):
        raise exception.NotFound()


def _check_optical_switch_id(optical_switch_id):
    if (optical_switch_id and len(optical_switch_id) >
            models.OpticalSwitch.id.property.columns[0].type.length):
        raise exception.NotFound()


@retry
def _cinder_volume_get(context, cinder_volume_id=None, role_id=None,
                       marker=None, session=None, force_show_deleted=False):
    """Get an cinder_volume or raise if it does not exist."""
    if cinder_volume_id is not None:
        _check_cinder_volume_id(cinder_volume_id)
    session = session or get_session()

    try:
        if cinder_volume_id is not None:
            query = session.query(models.CinderVolume).filter_by(
                id=cinder_volume_id).filter_by(deleted=False)
        elif role_id is not None:
            query = session.query(models.CinderVolume).filter_by(
                role_id=role_id).filter_by(deleted=False)
        else:
            query = session.query(models.CinderVolume).filter_by(deleted=False)
        # filter out deleted items if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)

        if cinder_volume_id is not None:
            cinder_volume = query.one()
        else:
            cinder_volume = query.all()
    except sa_orm.exc.NoResultFound:
        msg = "No cinder_volume found with ID %s" % cinder_volume_id
        LOG.debug(msg)
        raise exception.NotFound(msg)

    return cinder_volume


@retry
def _optical_switch_get(context, optical_switch_id=None,
                        role_id=None, marker=None, session=None,
                        force_show_deleted=False):
    """Get an optical switch or raise if it does not exist."""
    if optical_switch_id is not None:
        _check_optical_switch_id(optical_switch_id)
    session = session or get_session()

    try:
        if optical_switch_id is not None:
            query = session.query(models.OpticalSwitch).\
                filter_by(id=optical_switch_id).filter_by(deleted=False)
        elif role_id is not None:
            query = session.query(models.OpticalSwitch).\
                filter_by(role_id=role_id).filter_by(deleted=False)
        else:
            query = session.query(models.OpticalSwitch).\
                filter_by(deleted=False)
        # filter out deleted images if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)

        if optical_switch_id is not None:
            optical_switch = query.one()
        else:
            optical_switch = query.all()
    except sa_orm.exc.NoResultFound:
        msg = "No optical switch found with ID %s" % optical_switch_id
        LOG.debug(msg)
        raise exception.NotFound(msg)

    return optical_switch


@retry
@utils.no_4byte_params
def _cinder_volume_update(context, values, cinder_volume_id):
    """
    Used internally by cinder_volume_add and project_update

    :param context: Request context
    :param values: A dict of attributes to set
    :param cinder_volume_id: If None, create the cinder_volume, otherwise,
    find and update it
    """

    # NOTE(jbresnah) values is altered in this so a copy is needed
    values = values.copy()
    session = get_session()
    with session.begin():
        if cinder_volume_id:
            # Don't drop created_at if we're passing it in...
            _drop_protected_attrs(models.CinderVolume, values)
            # NOTE(iccha-sethi): updated_at must be explicitly set in case
            #                   only ImageProperty table was modifited
            values['updated_at'] = timeutils.utcnow()
            # Validate fields for projects table. This is similar to what
            # is done for the query result update except that we need to do it
            # prior in this case.
            # TODO(dosaboy): replace this with a dict comprehension once py26
            #                support is deprecated.
            query = session.query(models.CinderVolume).filter_by(
                id=cinder_volume_id).filter_by(deleted=False)
            updated = query.update(values, synchronize_session='fetch')

            if not updated:
                msg = (_('update cinder_volume_id %(cinder_volume_id)s failed')
                       % {'cinder_volume_id': cinder_volume_id})
                raise exception.Conflict(msg)
        else:
            cinder_volume_ref = models.CinderVolume()
            cinder_volume_ref.update(values)
            _update_values(cinder_volume_ref, values)
            try:
                cinder_volume_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("cinder_volume ID %s already exists!"
                                          % values['id'])

            cinder_volume_id = cinder_volume_ref.id
    return _cinder_volume_get(context, cinder_volume_id)


@retry
@utils.no_4byte_params
def _optical_switch_update(context, values, optical_switch_id):
    """
    Used internally by optical_switch_add and project_update

    :param context: Request context
    :param values: A dict of attributes to set
    :param optical_switch_id: If None, create the optical switch, otherwise,
    find and update it
    """

    # NOTE(jbresnah) values is altered in this so a copy is needed
    values = values.copy()
    session = get_session()
    with session.begin():
        if optical_switch_id:
            _drop_protected_attrs(models.OpticalSwitch, values)
            values['updated_at'] = timeutils.utcnow()
            # TODO(dosaboy): replace this with a dict comprehension once py26
            query = session.query(models.OpticalSwitch).\
                filter_by(id=optical_switch_id).filter_by(deleted=False)
            updated = query.update(values, synchronize_session='fetch')

            if not updated:
                msg = (_('update optical_switch_id '
                         '%(optical_switch_id)s failed') %
                       {'optical_switch_id': optical_switch_id})
                raise exception.Conflict(msg)
        else:
            optical_switch_ref = models.OpticalSwitch()
            optical_switch_ref.update(values)
            _update_values(optical_switch_ref, values)
            try:
                optical_switch_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("optical_switch ID %s "
                                          "already exists!" % values['id'])

            optical_switch_id = optical_switch_ref.id
    return _optical_switch_get(context, optical_switch_id)


@retry
def cinder_volume_add(context, values):
    """Add an cluster from the values dictionary."""
    return _cinder_volume_update(context, values, None)


@retry
def cinder_volume_destroy(context, cinder_volume_id):
    """Destroy the service_disk or raise if it does not exist."""
    session = get_session()
    with session.begin():
        cinder_volume_ref = _cinder_volume_get(context, cinder_volume_id,
                                               session=session)
        cinder_volume_ref.delete(session=session)
    return cinder_volume_ref


@retry
def cinder_volume_update(context, cinder_volume_id, values):
    """
    Set the given properties on an cluster and update it.

    :raises NotFound if cluster does not exist.
    """
    return _cinder_volume_update(context, values, cinder_volume_id)


@retry
def cinder_volume_detail(context, cinder_volume_id):
    cinder_volume_ref = _cinder_volume_get(context, cinder_volume_id)
    return cinder_volume_ref


@retry
def cinder_volume_list(context, filters=None, **param):
    """
    Get all hosts that match zero or more filters.

    :param filters: dict of filter keys and values. If a 'properties'
                    key is present, it is treated as a dict of key/value
                    filters on the host properties attribute
    :param marker: host id after which to start page
    :param limit: maximum number of hosts to return
    :param sort_key: list of host attributes by which results should be sorted
    :param sort_dir: directions in which results should be sorted (asc, desc)
    """
    filters = copy.deepcopy(filters) if filters else {}
    # showing_deleted = 'changes-since' in filters or filters.get('deleted',
    #                                                                False)
    role_id = None
    if 'role_id' in filters:
        role_id = filters.pop('role_id')

    cinder_volume_ref = _cinder_volume_get(context, role_id=role_id)
    return cinder_volume_ref


@retry
def optical_switch_add(context, values):
    """Add an cluster from the values dictionary."""
    return _optical_switch_update(context, values, None)


@retry
def optical_switch_list(context, filters=None, **param):
    filters = copy.deepcopy(filters) if filters else {}
    role_id = None
    if 'role_id' in filters:
        role_id = filters.pop('role_id')
    optical_switch_ref = _optical_switch_get(context, role_id=role_id)
    return optical_switch_ref


@retry
def optical_switch_detail(context, optical_switch_id):
    optical_switch_ref = _optical_switch_get(context, optical_switch_id)
    return optical_switch_ref


@retry
def optical_switch_update(context, optical_switch_id, values):
    return _optical_switch_update(context, values, optical_switch_id)


@retry
def optical_switch_destroy(context, optical_switch_id):
    """Destroy the optical_switch or raise if it does not exist."""
    session = get_session()
    with session.begin():
        optical_switch_ref = _optical_switch_get(context,
                                                 optical_switch_id,
                                                 session=session)
        optical_switch_ref.delete(session=session)
    return optical_switch_ref


@retry
def hwm_add(context, values):
    """add hwm to daisy."""
    return _hwm_update(context, values, None)


@retry
def hwm_update(context, hwm_id, values):
    """update cluster template to daisy."""
    return _hwm_update(context, values, hwm_id)


@retry
@utils.no_4byte_params
def _hwm_update(context, values, hwm_id):
    """update or add hwm to daisy."""
    values = values.copy()
    session = get_session()
    with session.begin():
        if hwm_id:
            hwm_ref = _hwm_get(context, hwm_id, session=session)
        else:
            hwm_ref = models.Hwm()

        if hwm_id:
            # Don't drop created_at if we're passing it in...
            _drop_protected_attrs(models.Hwm, values)
            # NOTE(iccha-sethi): updated_at must be explicitly set in case
            #                   only ImageProperty table was modifited
            values['updated_at'] = timeutils.utcnow()

        if hwm_id:
            if values.get('id', None):
                del values['id']
            hwm_ref.update(values)
            _update_values(hwm_ref, values)
            try:
                hwm_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("Node ID %s already exists!"
                                          % values['id'])
        else:
            hwm_ref.update(values)
            _update_values(hwm_ref, values)
            try:
                hwm_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("Node ID %s already exists!"
                                          % values['id'])

    return hwm_get(context, hwm_ref.id)


@retry
def hwm_destroy(context, hwm_id, session=None, force_show_deleted=False):
    session = session or get_session()
    with session.begin():
        hwm_ref = _hwm_get(context, hwm_id, session=session)
        hwm_ref.delete(session=session)
        return hwm_ref


@retry
def _hwm_get(context, hwm_id, session=None, force_show_deleted=False):
    """Get an hwm or raise if it does not exist."""
    session = session or get_session()
    try:
        query = session.query(models.Hwm).filter_by(id=hwm_id)

        # filter out deleted images if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)
        hwm = query.one()
        return hwm
    except sa_orm.exc.NoResultFound:
        msg = "No hwm found with ID %s" % hwm_id
        LOG.debug(msg)
        raise exception.NotFound(msg)


@retry
def hwm_get(context, hwm_id, session=None, force_show_deleted=False):
    hwm = _hwm_get(context, hwm_id, session=session,
                   force_show_deleted=force_show_deleted)
    return hwm


@retry
def hwm_get_all(context, filters=None, marker=None, limit=None, sort_key=None,
                sort_dir=None):
    sort_key = ['created_at'] if not sort_key else sort_key

    default_sort_dir = 'desc'

    if not sort_dir:
        sort_dir = [default_sort_dir] * len(sort_key)
    elif len(sort_dir) == 1:
        default_sort_dir = sort_dir[0]
        sort_dir *= len(sort_key)

    filters = filters or {}
    showing_deleted = 'changes-since' in filters or filters.get('deleted',
                                                                False)
    marker_hwm = None
    if marker is not None:
        marker_hwm = _hwm_get(context, marker,
                              force_show_deleted=showing_deleted)

    for key in ['created_at', 'id']:
        if key not in sort_key:
            sort_key.append(key)
            sort_dir.append(default_sort_dir)

    session = get_session()
    query = session.query(models.Hwm).filter_by(deleted=showing_deleted)

    query = _paginate_query(query, models.Hwm, limit, sort_key,
                            marker=marker_hwm,
                            sort_dir=None,
                            sort_dirs=sort_dir)
    hwms = []
    for hwm in query.all():
        hwm = hwm.to_dict()
        hwms.append(hwm)
    return hwms


@retry
def template_add(context, values):
    """add cluster template to daisy."""
    return _template_update(context, values, None)


@retry
def template_update(context, template_id, values):
    """update cluster template to daisy."""
    return _template_update(context, values, template_id)


@retry
@utils.no_4byte_params
def _template_update(context, values, template_id):
    """update or add cluster template to daisy."""
    values = values.copy()
    session = get_session()
    with session.begin():
        if template_id:
            template_ref = _template_get(context, template_id, session=session)
        else:
            template_ref = models.Template()

        if template_id:
            # Don't drop created_at if we're passing it in...
            _drop_protected_attrs(models.Template, values)
            # NOTE(iccha-sethi): updated_at must be explicitly set in case
            #                   only ImageProperty table was modifited
            values['updated_at'] = timeutils.utcnow()

        if template_id:
            if values.get('id', None):
                del values['id']
            template_ref.update(values)
            _update_values(template_ref, values)
            try:
                template_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("Node ID %s already exists!"
                                          % values['id'])
        else:
            template_ref.update(values)
            _update_values(template_ref, values)
            try:
                template_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("Node ID %s already exists!"
                                          % values['id'])

    return template_get(context, template_ref.id)


@retry
def _template_get(context, template_id, session=None,
                  force_show_deleted=False):
    """Get an host or raise if it does not exist."""

    session = session or get_session()
    try:
        query = session.query(models.Template).filter_by(id=template_id)

        # filter out deleted items if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)
        template = query.one()
        return template
    except sa_orm.exc.NoResultFound:
        msg = "No template found with ID %s" % template_id
        LOG.debug(msg)
        raise exception.NotFound(msg)


def template_get(context, template_id, session=None, force_show_deleted=False):
    template = _template_get(context, template_id, session=session,
                             force_show_deleted=force_show_deleted)
    return template


@retry
def template_destroy(context, template_id, session=None,
                     force_show_deleted=False):
    session = session or get_session()
    with session.begin():
        template_ref = _template_get(context, template_id, session=session)
        template_ref.delete(session=session)
        return template_ref


@retry
def template_get_all(context, filters=None, marker=None, limit=None,
                     sort_key=None, sort_dir=None):
    sort_key = ['created_at'] if not sort_key else sort_key

    default_sort_dir = 'desc'

    if not sort_dir:
        sort_dir = [default_sort_dir] * len(sort_key)
    elif len(sort_dir) == 1:
        default_sort_dir = sort_dir[0]
        sort_dir *= len(sort_key)

    filters = copy.deepcopy(filters) if filters else {}

    showing_deleted = 'changes-since' in filters or filters.get('deleted',
                                                                False)
    marker_template = None
    if marker is not None:
        marker_template = _template_get(context,
                                        marker,
                                        force_show_deleted=showing_deleted)

    for key in ['created_at', 'id']:
        if key not in sort_key:
            sort_key.append(key)
            sort_dir.append(default_sort_dir)

    session = get_session()

    query = session.query(models.Template).filter_by(deleted=showing_deleted)

    query = _paginate_query(query, models.Template, limit,
                            sort_key,
                            marker=marker_template,
                            sort_dir=None,
                            sort_dirs=sort_dir)
    if 'name' in filters:
        name = filters.pop('name')
        query = session.query(models.Template).filter_by(
            deleted=False).filter_by(name=name)
    if 'type' in filters:
        type = filters.pop('type')
        query = session.query(models.Template).filter_by(
            deleted=False).filter_by(type=type)
    templates = []
    for template in query.all():
        template = template.to_dict()
        templates.append(template)
    return templates


@retry
def host_template_add(context, values):
    """add host template to daisy."""
    return _host_template_update(context, values, None)


@retry
def host_template_update(context, template_id, values):
    """update host template to daisy."""
    return _host_template_update(context, values, template_id)


@retry
def _host_template_update(context, values, template_id):
    """update or add cluster template to daisy."""
    values = values.copy()
    session = get_session()
    with session.begin():
        if template_id:
            template_ref = _host_template_get(
                context, template_id, session=session)
        else:
            template_ref = models.HostTemplate()

        if template_id:
            # Don't drop created_at if we're passing it in...
            _drop_protected_attrs(models.HostTemplate, values)
            # NOTE(iccha-sethi): updated_at must be explicitly set in case
            #                   only ImageProperty table was modifited
            values['updated_at'] = timeutils.utcnow()

        if template_id:
            if values.get('id', None):
                del values['id']
            template_ref.update(values)
            _update_values(template_ref, values)
            try:
                template_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("Node ID %s already exists!"
                                          % values['id'])
        else:
            template_ref.update(values)
            _update_values(template_ref, values)
            try:
                template_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("Node ID %s already exists!"
                                          % values['id'])

    return host_template_get(context, template_ref.id)


@retry
def _host_template_get(context, template_id, session=None,
                       force_show_deleted=False):
    """Get an host or raise if it does not exist."""

    session = session or get_session()
    try:
        query = session.query(models.HostTemplate).filter_by(id=template_id)

        # filter out deleted items if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)
        template = query.one()
        return template
    except sa_orm.exc.NoResultFound:
        msg = "No host_template found with ID %s" % template_id
        LOG.debug(msg)
        raise exception.NotFound(msg)


def host_template_get(context, template_id, session=None,
                      force_show_deleted=False):
    template = _host_template_get(context, template_id, session=session,
                                  force_show_deleted=force_show_deleted)
    return template


@retry
def host_template_destroy(context, template_id, session=None,
                          force_show_deleted=False):
    session = session or get_session()
    with session.begin():
        template_ref = _host_template_get(context, template_id,
                                          session=session)
        template_ref.delete(session=session)
        return template_ref


@retry
def host_template_get_all(context, filters=None, marker=None, limit=None,
                          sort_key=None, sort_dir=None):
    sort_key = ['created_at'] if not sort_key else sort_key

    default_sort_dir = 'desc'

    if not sort_dir:
        sort_dir = [default_sort_dir] * len(sort_key)
    elif len(sort_dir) == 1:
        default_sort_dir = sort_dir[0]
        sort_dir *= len(sort_key)

    filters = copy.deepcopy(filters) if filters else {}

    showing_deleted = 'changes-since' in filters or filters.get('deleted',
                                                                False)
    marker_template = None
    if marker is not None:
        marker_template = _host_template_get(
            context,
            marker,
            force_show_deleted=showing_deleted)

    for key in ['created_at', 'id']:
        if key not in sort_key:
            sort_key.append(key)
            sort_dir.append(default_sort_dir)

    session = get_session()

    query = session.query(models.HostTemplate).filter_by(
        deleted=showing_deleted)

    query = _paginate_query(query, models.HostTemplate, limit,
                            sort_key,
                            marker=marker_template,
                            sort_dir=None,
                            sort_dirs=sort_dir)
    if 'cluster_name' in filters:
        cluster_name = filters.pop('cluster_name')
        query = session.query(models.HostTemplate).filter_by(
            deleted=False).filter_by(cluster_name=cluster_name)
    if 'name' in filters:
        name = filters.pop('name')
        query = session.query(models.HostTemplate).filter_by(
            deleted=False).filter_by(name=name)
    templates = []
    for template in query.all():
        template = template.to_dict()
        templates.append(template)
    return templates


@retry
def host_interfaces_get_all(context, filters=None):
    filters = copy.deepcopy(filters) if filters else {}
    session = get_session()
    query = session.query(models.HostInterface).filter_by(deleted=False)

    if 'host_id' in filters:
        host_id = filters.pop('host_id')
        query = query.filter_by(host_id=host_id)
    if 'ip' in filters:
        ip = filters.pop('ip')
        query = query.filter_by(ip=ip)
    if 'mac' in filters:
        mac = filters.pop('mac')
        query = query.filter_by(mac=mac)
    if 'pci' in filters:
        pci = filters.pop('pci')
        query = query.filter_by(pci=pci)
    if not filters.get('is_vf'):
        query = query.filter_by(is_vf=False)
    host_interfaces = []
    for host_interface in query.all():
        if host_interface.is_support_vf:
            host_interface.vf = _get_host_interface_vf_info(
                context,
                host_interface.id,
                session)
        host_interface = host_interface.to_dict()
        host_interfaces.append(host_interface)
    return host_interfaces


@retry
def version_add(context, values):
    """add version to daisy."""
    return _version_update(context, values, None)


@retry
def version_update(context, version_id, values):
    """update version  to daisy."""
    return _version_update(context, values, version_id)


@retry
def verify_version_info(version_info):
    # 新增和更新版本文件信息时，校验参数合法性
    session = get_session()
    if version_info.get('target_id') and version_info.get('type'):
        version_configs = session.query(models.VersionConfig).filter_by(
            deleted=False, target_id=version_info['target_id'])
        for config in version_configs:
            if config.file_type == version_info['type']:
                return

        raise ValueError('unsupported file type: %s' % version_info['type'])


@retry
@utils.no_4byte_params
def _version_update(context, values, version_id):
    """update or add version to daisy."""
    verify_version_info(values)
    values = values.copy()
    session = get_session()
    with session.begin():
        if version_id:
            version_ref = _version_get(context, version_id, session=session)
        else:
            version_ref = models.Version()

        if version_id:
            # Don't drop created_at if we're passing it in...
            _drop_protected_attrs(models.Version, values)
            # NOTE(iccha-sethi): updated_at must be explicitly set in case
            #                   only ImageProperty table was modifited
            values['updated_at'] = timeutils.utcnow()

        if version_id:
            if values.get('id', None):
                del values['id']
            version_ref.update(values)
            _update_values(version_ref, values)
            try:
                version_ref.status = ""
                version_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("Node ID %s already exists!"
                                          % values['id'])
        else:
            version_ref.update(values)
            _update_values(version_ref, values)
            try:
                version_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("Node ID %s already exists!"
                                          % values['id'])

    return version_get(context, version_ref.id)


@retry
def _version_get(context, version_id, session=None, force_show_deleted=False):
    """Get an host or raise if it does not exist."""
    session = session or get_session()
    try:
        query = session.query(models.Version).filter_by(id=version_id)

        # filter out deleted images if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)
        version = query.one()
        if version.target_id:
            targets = target_get(context, id=version.target_id)
            if targets:
                setattr(version, 'target_name', targets[0]['name'])
        used_flag = is_version_patch_used(
            context, {'version_id': version.id})
        if used_flag:
            version.status = constant.STATUS_USED
        else:
            version.status = constant.STATUS_UNUSED

        return version
    except sa_orm.exc.NoResultFound:
        msg = "No version found with ID %s" % version_id
        LOG.debug(msg)
        raise exception.NotFound(msg)


def version_get(context, version_id, session=None, force_show_deleted=False):
    version = _version_get(context, version_id, session=session,
                           force_show_deleted=force_show_deleted)
    return version


@retry
def get_version_by_name(context, version_name, show_deleted=False):
    session = get_session()
    try:
        query = session.query(models.Version).filter_by(
            name=version_name).filter_by(deleted=show_deleted)
        version = query.one()
        if version.target_id:
            targets = target_get(context, id=version.target_id)
            setattr(version, 'target_name', targets[0]['name'])
        return version
    except sa_orm.exc.NoResultFound:
        msg = "No version found for %s" % version_name
        LOG.warn(msg)
        raise exception.NotFound(msg)


def get_patch_version_by_name(context, patch_name, show_deleted=False):
    filters = {"name": patch_name}
    patch_list = get_patch_version_info(context, filters, show_deleted)
    if len(patch_list) > 0:
        return patch_list[0]
    msg = "No patch found for %s" % patch_name
    LOG.error(msg)
    raise exception.NotFound(msg)


@retry
def get_patch_version_info(context, filters, show_deleted=False):
    filters = copy.deepcopy(filters) if filters else {}
    session = get_session()
    query = session.query(models.VersionPatch).filter_by(deleted=show_deleted)

    if 'id' in filters:
        patch_id = filters.pop('id')
        query = query.filter_by(id=patch_id)
    if 'name' in filters:
        patch_name = filters.pop('name')
        query = query.filter_by(name=patch_name)

    patch_list = []
    for patch_record in query.all():
        patch = patch_record.to_dict()

        if patch.get("version_id", None):
            sys_version = version_get(context, patch["version_id"])
            patch["target_name"] = getattr(sys_version, "target_name")
            patch["target_id"] = getattr(sys_version, "target_id")
            patch["type"] = getattr(sys_version, "type")
        patch["is_patch"] = True

        patch_list.append(patch)

    return patch_list


@retry
def version_destroy(context: Any, version_id: str,
                    session: session.Session | None = None,
                    force_show_deleted: bool = False) -> models.Version:
    cluster_version_delete(context, version_id=version_id)
    session = session or get_session()
    _patch_version_relation_delete_by_verison_id(context, version_id, session=session)
    del_version_dispatch_status(version_id=version_id, session=session)
    with session.begin():
        version_ref = _version_get(context, version_id, session=session)
        version_ref.delete(session=session)
        return version_ref


@retry
def version_destroy_with_patches(
        context: Any, version_id: str,
        session: session.Session | None = None,
        force_show_deleted: bool = False) -> models.Version:
    session = session or get_session()
    patches = version_patch_get_all(
        context, filters={'version_id': version_id})
    with session.begin():
        for patch in patches:
            version_patch_destroy(context, patch['id'], session=session)
        cluster_version_delete(context, version_id=version_id)
        del_version_dispatch_status(version_id=version_id, session=session)
        version_ref = _version_get(context, version_id, session=session)
        version_ref.delete(session=session)
        return version_ref


# Started by AICoder, pid:8ee66if48a15f52145c40b53e096d7464852dbb3
@retry
def versions_get(filters=None, session=None,
                 order_by=None, can_see_deleted=False):
    session = session or get_session()
    query = session.query(models.Version)

    if not can_see_deleted:
        query = query.filter_by(deleted=False)

    if filters:
        for key, value in filters.items():
            if hasattr(models.Version, key):
                if isinstance(value, list):
                    query = query.filter(
                        getattr(models.Version, key).in_(value))
                else:
                    query = query.filter(getattr(models.Version, key) == value)

    if order_by:
        if hasattr(models.Version, order_by):
            query = query.order_by(getattr(models.Version, order_by))
        else:
            raise ValueError(f"Invalid order_by column: {order_by}")

    results_dict = [result.to_dict() for result in query.all()]
    return results_dict
# Ended by AICoder, pid:8ee66if48a15f52145c40b53e096d7464852dbb3


# Started by AICoder, pid:81d091a6f7x55a4144f8088e406e333005d7d6a8
@retry
def column_host_versions(columns=None, filters=None, session=None,
                         order_by=None, can_see_deleted=False):
    session = session or get_session()

    if columns:
        if isinstance(columns, str):
            columns = [col.strip() for col in
                       columns.split(',') if col.strip()]
        columns = [getattr(models.HostVersions, col)
                   for col in columns if hasattr(models.HostVersions, col)]
        query = session.query(*columns)
    else:
        query = session.query(models.HostVersions)

    # 过滤 deleted=True 的数据
    if not can_see_deleted:
        query = query.filter_by(deleted=False)

    if filters:
        for key, value in filters.items():
            if not hasattr(models.HostVersions, key):
                continue
            if isinstance(value, list):
                query = query.filter(
                    getattr(models.HostVersions, key).in_(value))
            else:
                query = query.filter(
                    getattr(models.HostVersions, key) == value)

    if order_by:
        if hasattr(models.HostVersions, order_by):
            query = query.order_by(getattr(models.HostVersions, order_by))
        else:
            raise ValueError(f"Invalid order_by column: {order_by}")
    results = query.all()
    if columns:
        results_dict = [{col.name: getattr(res, col.name)
                         for col in columns} for res in results]
    else:
        results_dict = [result.to_dict() for result in results]
    return results_dict
# Ended by AICoder, pid:81d091a6f7x55a4144f8088e406e333005d7d6a8


@retry
def version_get_all(context, filters=None, marker=None, limit=None,
                    sort_key=None, sort_dir=None):
    """
    Get all versions that match zero or more filters.
    """
    sort_key = ['created_at'] if not sort_key else sort_key

    default_sort_dir = 'desc'

    if not sort_dir:
        sort_dir = [default_sort_dir] * len(sort_key)
    elif len(sort_dir) == 1:
        default_sort_dir = sort_dir[0]
        sort_dir *= len(sort_key)

    filters = filters or {}

    showing_deleted = 'changes-since' in filters or filters.get('deleted',
                                                                False)
    marker_version = None
    if marker is not None:
        marker_version = _version_get(context,
                                      marker,
                                      force_show_deleted=showing_deleted)

    for key in ['created_at', 'id']:
        if key not in sort_key:
            sort_key.append(key)
            sort_dir.append(default_sort_dir)

    session = get_session()
    # 通过传入的过滤器如（name\type\version\status\target_id）等在versions表中找到符合要求的数据（系统版本信息）
    if 'name' in filters:
        name = filters.get('name')
        query = session.query(models.Version).filter_by(deleted=False).\
            filter_by(name=name)
    elif 'type' in filters:
        type = filters.get('type')
        query = session.query(models.Version).filter_by(deleted=False).\
            filter_by(type=type)
    elif 'version' in filters:
        version = filters.get('version')
        query = session.query(models.Version).filter_by(deleted=False).\
            filter_by(version=version)
    elif 'status' in filters:
        status = filters.get('status')
        query = session.query(models.Version).filter_by(deleted=False).\
            filter_by(status=status)
    else:
        query = session.query(models.Version).filter_by(deleted=False)
    if filters.get('target_id'):
        query = query.filter_by(target_id=filters['target_id'])
    if filters.get('target_name'):
        target_name = filters['target_name']
        target_ref = session.query(models.Targets).filter_by(deleted=False). \
            filter_by(name=target_name).first()
        if target_ref:
            query = query.filter_by(target_id=target_ref.id)

    query = _paginate_query(query, models.Version, limit,
                            sort_key,
                            marker=marker_version,
                            sort_dir=None,
                            sort_dirs=sort_dir)

    versions = []
    for version in query.all():
        version_dict = version.to_dict()
        used_flag = is_version_patch_used(
            context, {'version_id': version_dict['id']})
        if used_flag:
            version_dict['status'] = constant.STATUS_USED
        else:
            version_dict['status'] = constant.STATUS_UNUSED

        if version_dict.get('target_id'):
            targets = target_get(context, id=version_dict['target_id'])
            if targets:
                version_dict['target_name'] = targets[0]['name']
                version_dict['target_label'] = targets[0]['label']
        versions.append(version_dict)
    return versions


@retry
def version_patch_add(context, values):
    """add version to daisy."""
    return _version_patch_update(context, values, None)


@retry
def version_patch_update(context, version_patch_id, values):
    """update version  to daisy."""
    return _version_patch_update(context, values, version_patch_id)


@retry
def _version_patch_update(context, values, version_patch_id):
    """update or add version patch to daisy."""
    values = copy.deepcopy(values)
    session = get_session()
    if version_patch_id:
        version_patch_ref = _version_patch_get(context, version_patch_id,
                                               session=session)
    else:
        version_patch_ref = models.VersionPatch()

    if version_patch_id:
        # Don't drop created_at if we're passing it in...
        _drop_protected_attrs(models.VersionPatch, values)
        # NOTE(iccha-sethi): updated_at must be explicitly set in case
        #                   only ImageProperty table was modifited
        values['updated_at'] = timeutils.utcnow()
    version_ids = values.pop('version_ids', None)
    if version_patch_id:
        if values.get('id', None):
            del values['id']
        version_patch_ref.update(values)
        _update_values(version_patch_ref, values)
        try:
            version_patch_ref.save(session=session)
        except db_exception.DBDuplicateEntry:
            raise exception.Duplicate("version patch ID %s already exists!"
                                      % values['id'])
        relations = session.query(models.PatchSystemVersion).filter_by(
            deleted=False).filter_by(patch_id=version_patch_id).all()
        exist_relation_version_ids = {relation.version_id
                                      for relation in relations}
        need_save_relation_version_ids = (set(version_ids) -
                                          exist_relation_version_ids)
        for version_id in need_save_relation_version_ids:
            version_patch_relation = models.PatchSystemVersion(
                version_id=version_id, patch_id=version_patch_id)
            version_patch_relation.save(session=session)
    else:
        version_patch_ref.update(values)
        _update_values(version_patch_ref, values)
        try:
            version_patch_ref.save(session=session)
        except db_exception.DBDuplicateEntry:
            raise exception.Duplicate("version patch ID %s already exists!"
                                      % values['id'])
        for version_id in version_ids:
            version_patch_relation = models.PatchSystemVersion(
                version_id=version_id, patch_id=version_patch_ref.id)
            version_patch_relation.save(session=session)
    return version_patch_get(context, version_patch_ref.id)


# v1 interface, Abandoned
@retry
def add_host_patch_history(context, values):
    """add version to daisy."""
    return _host_patch_history_update(context, values, None)


# v1 interface, Abandoned
@retry
def _host_patch_history_update(context, values, patch_history_id):
    """update or add patch history to daisy."""
    values = values.copy()
    session = get_session()
    with session.begin():
        if patch_history_id:
            patch_history_ref = _patch_history_get(context, patch_history_id,
                                                   session=session)
            # Don't drop created_at if we're passing it in...
            _drop_protected_attrs(models.HostPatchHistory, values)
            # NOTE(iccha-sethi): updated_at must be explicitly set in case
            #                   only ImageProperty table was modifited
            values['updated_at'] = timeutils.utcnow()
            if values.get('id', None):
                del values['id']
            patch_history_ref.update(values)
            _update_values(patch_history_ref, values)
            try:
                patch_history_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("version patch ID %s already exists!"
                                          % values['id'])
        else:
            patch_history_ref = models.HostPatchHistory()
            patch_history_ref.update(values)
            _update_values(patch_history_ref, values)
            try:
                patch_history_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("version patch ID %s already exists!"
                                          % values['id'])
    return patch_history_get(context, patch_history_ref.id)


# v1 interface, Abandoned
@retry
def _patch_history_get(context, id, session=None,
                       force_show_deleted=False):
    """Get an patch history or raise if it does not exist."""

    session = session or get_session()
    try:
        query = session.query(models.HostPatchHistory).filter_by(
            id=id)

        # filter out deleted images if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)
        patch_history = query.one()
        return patch_history
    except sa_orm.exc.NoResultFound:
        msg = "No patch history patch found with ID %s" % id
        LOG.debug(msg)
        raise exception.NotFound(msg)


@retry
def get_patch_history_versions(filters):
    filters = copy.deepcopy(filters) if filters else {}
    session = get_session()
    query = session.query(models.HostPatchHistory).filter_by(
        deleted=False)
    if filters.get("version_id"):
        version_id = filters.pop("version_id")
        query = query.filter_by(version_id=version_id)
    if filters.get("patch_name"):
        patch_name = filters.pop("patch_name")
        query = query.filter_by(patch_name=patch_name)

    patch_historys = []
    for patch in query.all():
        patch_history = patch.to_dict()
        patch_historys.append(patch_history)
    return patch_historys


# v1 interface, Abandoned
def patch_history_get(context, id, session=None,
                      force_show_deleted=False):
    patch_history = _patch_history_get(context, id,
                                       session=session,
                                       force_show_deleted=force_show_deleted)
    return patch_history


# v1 interface, Abandoned
@retry
def list_host_patch_history(context, filters=None, marker=None, limit=None,
                            sort_key=None, sort_dir=None):
    sort_key = ['created_at'] if not sort_key else sort_key

    default_sort_dir = 'desc'

    if not sort_dir:
        sort_dir = [default_sort_dir] * len(sort_key)
    elif len(sort_dir) == 1:
        default_sort_dir = sort_dir[0]
        sort_dir *= len(sort_key)

    filters = copy.deepcopy(filters) if filters else {}

    showing_deleted = False
    for key in ['created_at', 'id']:
        if key not in sort_key:
            sort_key.append(key)
            sort_dir.append(default_sort_dir)

    session = get_session()
    query = session.query(models.HostPatchHistory).filter_by(
        deleted=showing_deleted)
    if 'version_id' in filters:
        version_id = filters.pop('version_id')
        query = query.filter_by(version_id=version_id)
    if 'host_id' in filters:
        host_id = filters.pop('host_id')
        query = query.filter_by(host_id=host_id)
    if 'type' in filters:
        version_type = filters.pop('type')
        query = query.filter_by(deleted=False).filter_by(type=version_type)
    patchs = []
    for patch_history in query.all():
        patch = patch_history.to_dict()
        patch['version_name'] = ""
        if patch['version_id'] != "":
            version_ref = _version_get(context, patch['version_id'])
            patch['version_name'] = version_ref.name
        patch['patch_id'] = ""
        if patch.get('patch_name'):
            patch_info = get_patch_version_info(context, {'name': patch["patch_name"]})
            if patch_info:
                patch["patch_id"] = patch_info[0].get("id", "")
        if patch.get('target_patch_id'):
            patch_info = get_patch_version_info(context, {'id': patch["target_patch_id"]})
            if patch_info:
                patch['target_patch_name'] = patch_info[0].get("name", "")
        patchs.append(patch)
    return patchs


@retry
def add_host_version_history(context, values):
    """add version to daisy."""
    return _host_version_history_update(context, values, None)


@retry
def update_host_version_history(context, values, id):
    """add version to daisy."""
    return _host_version_history_update(context, values, id)


# v1 interface, Abandoned
@retry
def _host_version_history_update(context, values, host_version_id):
    """update or add version history to daisy."""
    values = values.copy()
    session = get_session()
    with session.begin():
        if host_version_id:
            version_history_ref = _version_history_get(
                context, host_version_id, session=session)
            # Don't drop created_at if we're passing it in...
            _drop_protected_attrs(models.HostVersionHistory, values)
            # NOTE(iccha-sethi): updated_at must be explicitly set in case
            #                   only ImageProperty table was modifited
            values['updated_at'] = timeutils.utcnow()
            if values.get('id', None):
                del values['id']
            version_history_ref.update(values)
            _update_values(version_history_ref, values)
            try:
                version_history_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("version ID %s already exists!"
                                          % values['id'])
        else:
            version_history_ref = models.HostVersionHistory()
            version_history_ref.update(values)
            _update_values(version_history_ref, values)
            try:
                version_history_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate(
                    "version ID %s already exists!" % values['id'])
    return version_history_get(context, version_history_ref.id)


# v1 interface, Abandoned
def version_history_get(context, id, session=None,
                        force_show_deleted=False):
    version_history = _version_history_get(
        context,
        id,
        session=session,
        force_show_deleted=force_show_deleted)
    return version_history


# v1 interface, Abandoned
@retry
def _version_history_get(context, id, session=None,
                         force_show_deleted=False):
    """Get an version history or raise if it does not exist."""

    session = session or get_session()
    try:
        query = session.query(models.HostVersionHistory).filter_by(
            id=id)

        # filter out deleted images if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)
        version_history = query.one()
        return version_history
    except sa_orm.exc.NoResultFound:
        msg = "No version history found with ID %s" % id
        LOG.debug(msg)
        raise exception.NotFound(msg)


@retry
def delete_host_versions_by_version_ids(host_id, version_ids, session=None,
                                        force_show_deleted=False):
    session = session or get_session()

    try:
        with session.begin():
            query = session.query(models.HostVersions)
            if not force_show_deleted:
                query = query.filter_by(deleted=False)
            query = query.filter_by(host_id=host_id)
            query = query.filter(
                models.HostVersions.version_id.in_(version_ids))
            query.delete(synchronize_session='fetch')
    finally:
        session.close()


# v1 interface, Abandoned
@retry
def list_host_version_history(
        context: Any, filters: dict | None = None,
        sort_key: list[str] | None = None,
        sort_dir: list[str] | None = None) -> list[dict]:
    sort_key = ['created_at'] if not sort_key else sort_key

    default_sort_dir = 'desc'

    if not sort_dir:
        sort_dir = [default_sort_dir] * len(sort_key)
    elif len(sort_dir) == 1:
        default_sort_dir = sort_dir[0]
        sort_dir *= len(sort_key)

    filters = filters or {}

    for key in ['created_at', 'id']:
        if key not in sort_key:
            sort_key.append(key)
            sort_dir.append(default_sort_dir)

    session = get_session()
    query = _query_host_version_history(session, filters)
    versions: list = []
    for version_history in query.all():
        versions.append(_fill_target_version_name(
            session, version_history.to_dict()))
    return versions


def _query_host_version_history(
        session: session.Session,
        filters: dict | None = None) -> session.Query:
    filters = filters or {}
    query = session.query(models.HostVersionHistory).filter_by(deleted=False)
    for key in ('host_id', 'version_id', 'target_version_id',
                'type', 'has_rollback'):
        if key in filters:
            query = query.filter_by(**{key: filters[key]})
    return query


def _fill_target_version_name(session: session.Session,
                              version: dict | None) -> dict | None:
    if version and version.get("target_version_id"):
        version['target_version_name'] = ""
        version_info = session.query(models.Version).filter_by(
            id=version.get("target_version_id")).first()
        if version_info:
            version['target_version_name'] = version_info.get("name", "")
    return version


@retry
def get_sort_host_version_history(context, filters, session=None):
    session = session or get_session()
    host_id = filters['host_id']
    type = filters['type']
    sql = "select host_version_history.version_id as version_id, " \
          "host_version_history.target_version_id as target_version_id, " \
          "host_version_history.has_rollback as has_rollback, " \
          "versions.name as version_name, host_version_history.deleted from " \
          "host_version_history, versions where " \
          "host_version_history.version_id = versions.id and " \
          "host_version_history.type = '%s' and " \
          "host_version_history.host_id = '%s' order by " \
          "host_version_history.updated_at desc" % (type, host_id)
    refs = session.execute(sql).fetchall()
    host_versions = []
    for ref in refs:
        ref_dict = dict(ref._mapping)
        if ref_dict['deleted']:
            continue
        host_versions.append(ref_dict)
    return host_versions


@retry
def delete_host_version_historys_by_version_ids(host_id, version_ids,
                                                session=None,
                                                force_show_deleted=False):
    session = session or get_session()

    try:
        with session.begin():
            query = session.query(models.HostVersionHistory)

            if not force_show_deleted:
                query = query.filter_by(deleted=False)

            query = query.filter_by(host_id=host_id)
            query = query.filter(
                models.HostVersionHistory.version_id.in_(version_ids))
            query.delete(synchronize_session='fetch')

    finally:
        session.close()


@retry
def delete_hosts_version_historys_by_version_ids(version_ids,
                                                 session=None,
                                                 force_show_deleted=False):
    session = session or get_session()

    try:
        with session.begin():
            query = session.query(models.HostVersionHistory)

            if not force_show_deleted:
                query = query.filter_by(deleted=False)

            query = query.filter(
                models.HostVersionHistory.version_id.in_(version_ids))
            query.delete(synchronize_session='fetch')

    finally:
        session.close()


@retry
def host_version_history_destroy(context, host_version_id, session=None,
                                 force_show_deleted=False):
    session = session or get_session()
    with session.begin():
        host_version_ref = _version_history_get(context, host_version_id,
                                                session=session)
        host_version_ref.delete(session=session)
        return host_version_ref


def _host_version_history_destroy(context, session, host_id):
    query = session.query(models.HostVersionHistory).filter_by(
        host_id=host_id).filter_by(deleted=False)
    ver_history_ref = query.all()
    for ver_history in ver_history_ref:
        ver_history.delete(session=session)


@retry
def host_version_history_destroy_by_host(context, host_id):
    session = get_session()
    _host_version_history_destroy(context, session, host_id)


@retry
def delete_host_patch_historys_by_patch_names(
        patch_names: list, session: session.Session | None = None,
        force_show_deleted: bool = False) -> None:
    session = session or get_session()
    try:
        with session.begin():
            query = session.query(models.HostPatchHistory)

            if not force_show_deleted:
                query = query.filter_by(deleted=False)
            query = query.filter(
                models.HostPatchHistory.patch_name.in_(patch_names))
            query.delete(synchronize_session='fetch')
    finally:
        session.close()


@retry
def host_patch_history_destroy_use_host_id(context, host_id,
                                           session=None):
    session = session or get_session()
    _host_patch_history_destroy(context, session, host_id)


@retry
def hosts_patch_history_destroy(hosts_id, filters=None, session=None):
    filters = copy.deepcopy(filters) if filters else {}
    session = session or get_session()
    query = session.query(models.HostPatchHistory).filter_by(
        deleted=False).filter(models.HostPatchHistory.host_id.in_(hosts_id))
    if 'type' in filters:
        type = filters.pop('type')
        query = query.filter_by(type=type)
    patch_history = query.all()
    for patch_history_ref in patch_history:
        patch_history_ref.delete(session=session)


def _host_patch_history_destroy(context, session, host_id):
    query = session.query(models.HostPatchHistory).filter_by(
        host_id=host_id).filter_by(deleted=False)
    patch_history = query.all()
    for patch_history_ref in patch_history:
        patch_history_ref.delete(session=session)


@retry
def get_patch_relation_versions(context, patch_id):
    session = get_session()
    query = session.query(models.PatchSystemVersion,
                          models.Version).filter(
        models.PatchSystemVersion.deleted == False).filter(    # noqa
        models.PatchSystemVersion.patch_id == patch_id).filter(
        models.PatchSystemVersion.version_id == models.Version.id)
    res = []
    for ref in query.all():
        res.append(ref.Version.to_dict())
    return res


@retry
def _version_patch_get(context, version_patch_id, session=None,
                       force_show_deleted=False):
    """Get an version patch or raise if it does not exist."""

    session = session or get_session()
    try:
        query = session.query(models.VersionPatch).filter_by(
            deleted=False).filter_by(id=version_patch_id)
        relations = session.query(models.PatchSystemVersion).filter_by(
            deleted=False).filter_by(patch_id=version_patch_id).all()
        if not relations:
            raise exception.NotFound("No version patch relation "
                                     "found with ID %s" % version_patch_id)
        versions = session.query(models.Version).filter_by(
            deleted=False).filter_by(id=relations[0].version_id)
        ref = query.one()
        ref.target_id = versions[0].target_id
        ref.version_ids = [relation.version_id for relation in relations]

        used_flag = is_version_patch_used(
            context, {'patch_id': version_patch_id})
        if used_flag:
            ref.status = constant.STATUS_USED
        else:
            ref.status = constant.STATUS_UNUSED
        return ref
    except sa_orm.exc.NoResultFound:
        msg = "No version patch found with ID %s" % version_patch_id
        LOG.debug(msg)
        raise exception.NotFound(msg)


def version_patch_get(context, version_patch_id, session=None,
                      force_show_deleted=False):
    version_patch = _version_patch_get(context, version_patch_id,
                                       session=session,
                                       force_show_deleted=force_show_deleted)
    return version_patch


@retry
def _patch_version_relation_delete(context, version_patch_id, session=None,
                                   force_show_deleted=False):
    session = session or get_session()
    query = session.query(models.PatchSystemVersion).filter(
        models.PatchSystemVersion.patch_id == version_patch_id)
    if not force_show_deleted and not context.can_see_deleted:
        query = query.filter_by(deleted=False)
    patch_system_relation_ref = query.all()
    for patch_system_relation in patch_system_relation_ref:
        patch_system_relation.delete(session=session)

@retry
def _patch_version_relation_delete_by_verison_id(
        context: Any, version_id: str, session: session.Session | None = None,
        force_show_deleted: bool = False) -> None:
    session = session or get_session()
    query = session.query(models.PatchSystemVersion).filter(
        models.PatchSystemVersion.version_id == version_id)
    if not force_show_deleted and not context.can_see_deleted:
        query = query.filter_by(deleted=False)
    patch_system_relation_ref = query.all()
    for patch_system_relation in patch_system_relation_ref:
        patch_system_relation.delete(session=session)


@retry
def version_patch_destroy(context: Any, version_patch_id: str, session: Any = None,
                          force_show_deleted: bool = False) -> models.VersionPatch:
    session = session or get_session()
    del_version_dispatch_status(version_id=version_patch_id, session=session)
    version_patch_ref = _version_patch_get(context, version_patch_id,
                                           session=session)
    version_patch_ref.delete(session=session)
    _patch_version_relation_delete(context, version_patch_id, session=session)
    return version_patch_ref


@retry
def version_patch_get_all(context, filters=None, marker=None, limit=None,
                          sort_key=None, sort_dir=None):
    """
    Get all version patchs that match zero or more filters.
    """
    sort_key = ['created_at'] if not sort_key else sort_key

    default_sort_dir = 'desc'

    if not sort_dir:
        sort_dir = [default_sort_dir] * len(sort_key)
    elif len(sort_dir) == 1:
        default_sort_dir = sort_dir[0]
        sort_dir *= len(sort_key)

    filters = filters or {}

    showing_deleted = 'changes-since' in filters or filters.get('deleted',
                                                                False)
    marker_version = None
    if marker is not None:
        marker_version = _version_patch_get(context,
                                            marker,
                                            force_show_deleted=showing_deleted)

    for key in ['created_at', 'id', 'version_id']:
        if key not in sort_key:
            sort_key.append(key)
            sort_dir.append(default_sort_dir)
    session = get_session()
    if 'name' in filters:
        name = filters.get('name')
        query = session.query(models.VersionPatch).filter_by(deleted=False).\
            filter_by(name=name)
    elif 'type' in filters:
        type = filters.get('type')
        query = session.query(models.VersionPatch).filter_by(deleted=False).\
            filter_by(type=type)
    elif 'version_id' in filters:
        version_id = filters.get('version_id')
        relate_versions = session.query(
            models.PatchSystemVersion).filter_by(
            version_id=version_id).filter_by(deleted=False).all()
        patches_id = [version.patch_id for version in relate_versions]
        query = session.query(models.VersionPatch).filter_by(
            deleted=False).filter(models.VersionPatch.id.in_(patches_id))
    elif 'status' in filters:
        status = filters.get('status')
        query = session.query(models.VersionPatch).filter_by(status=status)
    else:
        query = session.query(models.VersionPatch).filter_by(deleted=False)

    query = _paginate_query(query, models.VersionPatch, limit,
                            sort_key,
                            marker=marker_version,
                            sort_dir=None,
                            sort_dirs=sort_dir)

    version_patchs = []
    for version_patch in query.all():
        version_dict = version_patch.to_dict()
        used_flag = is_version_patch_used(
            context, {'patch_id': version_dict['id']})
        if used_flag:
            version_dict['status'] = constant.STATUS_USED
        else:
            version_dict['status'] = constant.STATUS_UNUSED
        version_patchs.append(version_dict)
    return version_patchs


@retry
def template_config_import(context, values):

    def delete_template_config(session, config_id):
        query = session.query(models.ConfigService).filter_by(
            config_id=config_id)
        for config_service in query.all():
            session.query(models.TemplateConfig).filter_by(
                id=config_service.config_id).delete()
            session.query(models.ConfigService).filter_by(
                config_id=config_service.config_id).delete()
            session.query(models.TemplateConfigRoles).filter_by(
                config_id=config_service.config_id).delete()
            session.query(models.TemplateService).filter_by(
                id=config_service.service_id).delete()

    def import_template_config_roles(session, config_id, roles):
        for role in roles:
            config_role = {
                "config_id": config_id,
                "role_name": role
            }
            template_config_roles_ref = models.TemplateConfigRoles()
            template_config_roles_ref.update(config_role)
            _update_values(template_config_roles_ref, config_role)
            try:
                template_config_roles_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate(
                    "template config role %s already exists!" % config_role)

    def import_template_config_service(session, config_id, service_id):
        config_service = {
            "config_id": config_id,
            "service_id": service_id}
        template_config_service_ref = models.ConfigService()
        template_config_service_ref.update(config_service)
        _update_values(template_config_service_ref, config_service)
        try:
            template_config_service_ref.save(session=session)
        except db_exception.DBDuplicateEntry:
            raise exception.Duplicate("Node %s already exists!"
                                      % config_service)

    def import_template_service(session, config_id, services):
        for service_name in services:
            template_service = {
                "service_name": service_name,
                "force_type": services[service_name].get("force_type")
            }
            template_service_ref = models.TemplateService()
            template_service_ref.update(template_service)
            _update_values(template_service_ref, template_service)
            try:
                template_service_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("Node ID %s already exists!"
                                          % template_service)
            import_template_config_service(session, config_id,
                                           template_service_ref.id)

    """import template function to daisy."""
    template = values.copy()
    template_configs = json.loads(template.get('template', None))
    session = get_session()
    with session.begin():
        for config_id in template_configs:
            delete_template_config(session, config_id)
            template_config_ref = models.TemplateConfig()
            template_config = template_configs[config_id]
            template_config.update({"id": config_id})
            if template_config.get("suggested_range"):
                template_config["suggested_range"] = json.dumps(
                    template_config["suggested_range"])
            else:
                template_config["suggested_range"] = None
            template_config_ref.update(template_config)
            _update_values(template_config_ref, template_config)
            try:
                template_config_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("Node ID %s already exists!"
                                          % config_id)
            service = template_configs[config_id].get("service", [])
            roles = template_configs[config_id].get("roles", [])
            import_template_service(session, config_id, service)
            import_template_config_roles(session, config_id, roles)
    return values


@retry
@utils.no_4byte_params
def _template_config_update(context, values, template_config_id):
    """update or add template config to daisy."""
    values = values.copy()
    session = get_session()
    with session.begin():
        if template_config_id:
            template_config_ref = _template_config_get(
                context, template_config_id, session=session)
        else:
            template_config_ref = models.TemplateConfig()

        if template_config_id:
            # Don't drop created_at if we're passing it in...
            _drop_protected_attrs(models.TemplateConfig, values)
            # NOTE(iccha-sethi): updated_at must be explicitly set in case
            #                   only ImageProperty table was modifited
            values['updated_at'] = timeutils.utcnow()

        if template_config_id:
            if values.get('id', None):
                del values['id']
            template_config_ref.update(values)
            _update_values(template_config_ref, values)
            try:
                template_config_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("Node ID %s already exists!"
                                          % values['id'])
        else:
            template_config_ref.update(values)
            _update_values(template_config_ref, values)
            try:
                template_config_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("Node ID %s already exists!"
                                          % values['id'])

    return template_config_get(context, template_config_ref.id)


@retry
def _template_config_get(context, template_config_id, session=None,
                         force_show_deleted=False):
    """Get an host or raise if it does not exist."""

    session = session or get_session()
    try:
        query = session.query(models.TemplateConfig).\
            filter_by(id=template_config_id)

        # filter out deleted images if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)
        template_config = query.one()
        return template_config
    except sa_orm.exc.NoResultFound:
        msg = "No template config found with ID %s" % template_config_id
        LOG.debug(msg)
        raise exception.NotFound(msg)


@retry
def template_config_get(context, template_config_id, session=None,
                        force_show_deleted=False):
    session = get_session()
    try:
        config = session.query(models.TemplateConfig).filter_by(
            id=template_config_id).filter_by(deleted=False).one()
    except sa_orm.exc.NoResultFound:
        msg = "No template config found with ID %s" % template_config_id
        LOG.debug(msg)
        raise exception.NotFound(msg)

    try:
        template_func = session.query(models.TemplateFuncConfigs).filter_by(
            config_id=config.id).filter_by(deleted=False).first()
    except sa_orm.exc.NoResultFound:
        msg = "No template func found with config ID %s" % template_config_id
        LOG.debug(msg)
        raise exception.NotFound(msg)

    template_config_meta = config.to_dict()
    filters = [
        models.TemplateConfig.id == template_config_id,
        models.TemplateConfig.id == models.ConfigService.config_id,
        models.ConfigService.service_id == models.TemplateService.id]
    query = session.query(models.TemplateConfig, models.ConfigService,
                          models.TemplateService).filter(sa_sql.and_(*filters))

    template_services = []
    for item in query.all():
        if item.TemplateService not in template_services:
            template_services.append(item.TemplateService)

    service_meta = [service.to_dict() for service in template_services]
    template_config_meta.update({'services': service_meta})

    filters = [
        models.TemplateConfig.id == template_config_id,
        models.TemplateConfig.id == models.TemplateConfigRoles.config_id]
    query = session.query(models.TemplateConfig, models.TemplateConfigRoles).\
        filter(sa_sql.and_(*filters))
    template_config_roles = []
    for item in query.all():
        if item.TemplateConfigRoles not in template_config_roles:
            template_config_roles.append(item.TemplateConfigRoles)
    role_meta = [template_config_role.to_dict() for template_config_role in
                 template_config_roles]
    template_config_meta.update({'roles': role_meta})

    template_config_meta.update({'template_func_id': template_func.id})
    template_config_meta.update({'func_id': template_func.func_id})
    return template_config_meta


@retry
def template_config_get_all(context, filters=None, marker=None, limit=None,
                            sort_key=None, sort_dir=None):
    """
    Get all template_configs that match zero or more filters.
    """
    sort_key = ['created_at'] if not sort_key else sort_key
    default_sort_dir = 'desc'

    if not sort_dir:
        sort_dir = [default_sort_dir] * len(sort_key)
    elif len(sort_dir) == 1:
        default_sort_dir = sort_dir[0]
        sort_dir *= len(sort_key)

    filters = copy.deepcopy(filters) if filters else {}
    showing_deleted = 'changes-since' in filters or filters.get('deleted',
                                                                False)
    marker_template_config = None
    if marker is not None:
        marker_template_config = _template_config_get(
            context, marker, force_show_deleted=showing_deleted)

    for key in ['created_at', 'id']:
        if key not in sort_key:
            sort_key.append(key)
            sort_dir.append(default_sort_dir)

    session = get_session()
    query = session.query(models.TemplateConfig).filter_by(deleted=False)

    query = _paginate_query(query, models.TemplateConfig, limit,
                            sort_key,
                            marker=marker_template_config,
                            sort_dir=None,
                            sort_dirs=sort_dir)

    template_configs = []
    for template_config in query.all():
        template_config_dict = template_config.to_dict()
        template_configs.append(template_config_dict)
    if 'func_id' in filters:
        func_id = filters.pop('func_id')
        query = session.query(models.TemplateFuncConfigs).\
            filter_by(deleted=False).filter_by(func_id=func_id)
        config_ids = []
        for template_func_config in query.all():
            template_func_config_dict = template_func_config.to_dict()
            config_ids.append(template_func_config_dict["config_id"])

        template_configs = [template_config
                            for template_config in template_configs
                            if template_config["id"] in config_ids]
    return template_configs


@retry
def template_func_import(context, values):

    def delete_template_func(session, func_id):
        session.query(models.TemplateFunc).filter_by(
            id=func_id).delete()
        session.query(models.TemplateFuncConfigs).filter_by(
            func_id=func_id).delete()

    def import_template_func_configs(session, func_id, configs):
        for config_id in configs:
            func_config = {
                "func_id": func_id,
                "config_id": config_id
            }
            template_func_config_ref = models.TemplateFuncConfigs()
            template_func_config_ref.update(func_config)
            _update_values(template_func_config_ref, func_config)
            try:
                template_func_config_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("Node %s already exists!"
                                          % func_config)

    """import template function to daisy."""
    template = values.copy()
    template_funcs = json.loads(template.get('template', None))
    session = get_session()
    with session.begin():
        for func_id in template_funcs:
            delete_template_func(session, func_id)
            template_func = template_funcs[func_id]
            template_func.update({"id": func_id})
            template_func_ref = models.TemplateFunc()
            template_func_ref.update(template_func)
            _update_values(template_func_ref, template_func)
            try:
                template_func_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("Node ID %s already exists!"
                                          % func_id)
            configs = template_funcs[func_id].get("config", [])
            import_template_func_configs(session, func_id, configs)
    return values


@retry
@utils.no_4byte_params
def _template_func_update(context, values, template_func_id):
    """update or add template function to daisy."""
    values = values.copy()
    session = get_session()
    with session.begin():
        if template_func_id:
            template_func_ref = _template_func_get(
                context, template_func_id, session=session)
        else:
            template_func_ref = models.TemplateFunc()

        if template_func_id:
            # Don't drop created_at if we're passing it in...
            _drop_protected_attrs(models.TemplateFunc, values)
            # NOTE(iccha-sethi): updated_at must be explicitly set in case
            #                   only ImageProperty table was modifited
            values['updated_at'] = timeutils.utcnow()

        if template_func_id:
            if values.get('id', None):
                del values['id']
            template_func_ref.update(values)
            _update_values(template_func_ref, values)
            try:
                template_func_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("Node ID %s already exists!"
                                          % values['id'])
        else:
            template_func_ref.update(values)
            _update_values(template_func_ref, values)
            try:
                template_func_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("Node ID %s already exists!"
                                          % values['id'])

    return template_func_get(context, template_func_ref.id)


@retry
def _template_func_get(context, template_func_id, session=None, force_show_deleted=False):
    """Get an host or raise if it does not exist."""
    session = session or get_session()
    try:
        query = session.query(models.TemplateFunc).filter_by(
            id=template_func_id)

        # filter out deleted images if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)
        template_func = query.one()
        return template_func
    except sa_orm.exc.NoResultFound:
        msg = "No template function found with ID %s" % template_func_id
        LOG.debug(msg)
        raise exception.NotFound(msg)


@retry
def template_func_get(context, template_func_id, filters=None, marker=None,
                      limit=None, sort_key=None, sort_dir=None):
    session = get_session()
    try:
        template_func = session.query(models.TemplateFunc).\
            filter_by(id=template_func_id).filter_by(deleted=False).one()
    except sa_orm.exc.NoResultFound:
        msg = "No template function found with ID %s" % template_func_id
        LOG.debug(msg)
        raise exception.NotFound(msg)

    template_func_metadata = template_func.to_dict()

    service_filter = [
        models.TemplateFunc.deleted == undeleted_flag,
        models.TemplateFuncConfigs.deleted == undeleted_flag,
        models.TemplateConfig.deleted == undeleted_flag,
        models.TemplateFunc.id == template_func_id,
        models.TemplateFuncConfigs.config_id ==
        models.TemplateConfig.id,
        models.TemplateFuncConfigs.func_id ==
        models.TemplateFunc.id]
    query = session.query(models.TemplateFunc, models.TemplateFuncConfigs,
                          models.TemplateConfig).\
        filter(sa_sql.and_(*service_filter))
    config_roles = {}
    role_names = set()
    for item in query.all():
        if item.TemplateConfig not in config_roles:
            config_roles.update({item.TemplateConfig: set()})
        config_role_query = session.query(models.TemplateConfigRoles).filter_by(
            config_id=item.TemplateConfig.id).filter_by(deleted=False)
        for config_role_item in config_role_query.all():
            config_roles[item.TemplateConfig].add(
                config_role_item.role_name)
            role_names.add(config_role_item.role_name)

    if 'cluster_id' in filters:
        role_hosts = {}
        host_filter = [
            models.Role.deleted == undeleted_flag,
            models.HostRole.deleted == undeleted_flag,
            models.Role.cluster_id == filters['cluster_id'],
            models.Role.id == models.HostRole.role_id,
            models.Role.name.in_(role_names)]
        query = session.query(models.Role, models.HostRole).\
            filter(sa_sql.and_(*host_filter))

        for item in query.all():
            target_status_filter = [
                models.TargetStatus.deleted == undeleted_flag,
                models.Targets.deleted == undeleted_flag,
                models.TargetStatus.target_id == models.Targets.id,
                models.Targets.name == 'tecs_config',
                models.TargetStatus.status == 'complete',
                models.TargetStatus.host_id == item.HostRole.host_id
            ]
            target_query = session.query(models.Targets, models.TargetStatus).\
                filter(sa_sql.and_(*target_status_filter))
            if not (target_query and target_query.first()):
                continue
            if item.Role.name not in role_hosts:
                role_hosts.update({item.Role.name: set()})
            role_hosts[item.Role.name].add(item.HostRole.host_id)

        host_configs_dict = {}
        for config, roles in config_roles.items():
            for role in roles:
                for host in role_hosts.get(role, []):
                    if host not in host_configs_dict:
                        host_configs_dict.update({host: set()})
                    host_configs_dict[host].add(config)

        active_hosts_id = get_target_active_hosts_id('tecs', session)

        host_configs_list = []
        for host_id, configs in host_configs_dict.items():
            if host_id not in active_hosts_id:
                continue
            host_config = {'host_id': host_id}
            config_list = [config.to_dict() for config in configs]
            host_config.update({'configs': config_list})
            host_configs_list.append(host_config)
        template_func_metadata.update({'template_configs': host_configs_list})
    else:
        configs_list = [config.to_dict() for config in config_roles]
        template_func_metadata.update({'template_configs': configs_list})
    return template_func_metadata


@retry
def get_targets_id_by_names(target_names):
    session = get_session()
    query_targets = session.query(models.Targets).filter_by(
        deleted=False).filter(models.Targets.name.in_(target_names)).all()
    return [query_target['id'] for query_target in query_targets]


@retry
def get_target_active_hosts_id(target_name, session=None):
    session = get_session()
    query_target = session.query(models.Targets).filter_by(
        name=target_name).filter_by(deleted=False)
    target = query_target.one()
    query_tgt_status = session.query(models.TargetStatus).filter_by(
        target_id=target['id']).filter_by(
        status='active').filter_by(deleted=False)
    active_hosts_id = []
    for tgt_status in query_tgt_status.all():
        tgt_status_dict = tgt_status.to_dict()
        active_hosts_id.append(tgt_status_dict.get('host_id'))
    return active_hosts_id


@retry
def get_hosts_id_target_status(targets_name, status_list, hosts_id=None):
    session = get_session()
    query_targets = session.query(models.Targets).filter_by(
        deleted=False).filter(models.Targets.name.in_(targets_name)).all()
    targets_id = [query_target['id'] for query_target in query_targets]
    if len(set(targets_name)) != len(set(targets_id)):
        msg = "Given targets name is %s, but get target id is %s"\
            % (targets_name, targets_id)
        LOG.error(msg)
        raise exception.NotFound(msg)
    query_tgt_status = session.query(models.TargetStatus).filter_by(
        deleted=False).filter(
        models.TargetStatus.target_id.in_(targets_id)).filter(
        models.TargetStatus.status.in_(status_list))
    if query_tgt_status.all() and hosts_id:
        query_tgt_status = query_tgt_status.filter(
            models.TargetStatus.host_id.in_(hosts_id))
    res_hosts_id = [item['host_id'] for item in query_tgt_status.all()]
    return res_hosts_id


@retry
def template_func_get_all(context, filters=None, marker=None, limit=None,
                          sort_key=None, sort_dir=None):
    """
    Get all template_func_configs that match zero or more filters.
    """
    sort_key = ['created_at'] if not sort_key else sort_key

    default_sort_dir = 'desc'

    if not sort_dir:
        sort_dir = [default_sort_dir] * len(sort_key)
    elif len(sort_dir) == 1:
        default_sort_dir = sort_dir[0]
        sort_dir *= len(sort_key)

    filters = filters or {}

    showing_deleted = 'changes-since' in filters or filters.get('deleted',
                                                                False)
    marker_template_func = None
    if marker is not None:
        marker_template_func = _template_func_get(
            context, marker, force_show_deleted=showing_deleted)

    for key in ['created_at', 'id']:
        if key not in sort_key:
            sort_key.append(key)
            sort_dir.append(default_sort_dir)

    session = get_session()
    query = session.query(models.TemplateFunc).filter_by(deleted=False)

    query = _paginate_query(query, models.TemplateFunc, limit,
                            sort_key,
                            marker=marker_template_func,
                            sort_dir=None,
                            sort_dirs=sort_dir)

    template_funcs = []
    for template_func in query.all():
        template_func_dict = template_func.to_dict()
        template_funcs.append(template_func_dict)
    return template_funcs


@retry
def _template_service_get(context, template_service_id, session=None,
                          force_show_deleted=False):
    """Get an host or raise if it does not exist."""

    session = session or get_session()
    try:
        query = session.query(models.TemplateService).\
            filter_by(id=template_service_id)

        # filter out deleted images if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)
        template_service = query.one()
        return template_service
    except sa_orm.exc.NoResultFound:
        msg = "No template function found with ID %s" % template_service_id
        LOG.debug(msg)
        raise exception.NotFound(msg)


def template_service_get(context, template_service_id, session=None,
                         force_show_deleted=False):
    template_service = _template_service_get(
        context, template_service_id, session=session,
        force_show_deleted=force_show_deleted)
    return template_service


@retry
def template_service_get_all(context, filters=None, marker=None, limit=None,
                             sort_key=None, sort_dir=None):
    """
    Get all template_service_configs that match zero or more filters.
    """
    sort_key = ['created_at'] if not sort_key else sort_key

    default_sort_dir = 'desc'

    if not sort_dir:
        sort_dir = [default_sort_dir] * len(sort_key)
    elif len(sort_dir) == 1:
        default_sort_dir = sort_dir[0]
        sort_dir *= len(sort_key)

    filters = filters or {}

    showing_deleted = 'changes-since' in filters or filters.get('deleted',
                                                                False)
    marker_template_service = None
    if marker is not None:
        marker_template_service = _template_service_get(
            context, marker, force_show_deleted=showing_deleted)

    for key in ['created_at', 'id']:
        if key not in sort_key:
            sort_key.append(key)
            sort_dir.append(default_sort_dir)

    session = get_session()
    query = session.query(models.TemplateService).filter_by(deleted=False)

    query = _paginate_query(query, models.TemplateService, limit,
                            sort_key,
                            marker=marker_template_service,
                            sort_dir=None,
                            sort_dirs=sort_dir)

    template_services = []
    for template_service in query.all():
        template_service_dict = template_service.to_dict()
        template_services.append(template_service_dict)

    if 'config_id' in filters:
        config_id = filters.pop('config_id')
        query = session.query(models.ConfigService).\
            filter_by(deleted=False).filter_by(config_id=config_id)
        service_ids = []
        for config_service in query.all():
            config_service_dict = config_service.to_dict()
            service_ids.append(config_service_dict["service_id"])
        template_services = [template_service
                             for template_service in template_services
                             if template_service["id"] in service_ids]
    return template_services


@retry
def _get_host_interface_vf_info(context, pf_interface_id, session=None):
    session = session or get_session()
    query = session.query(models.HostInterface).filter_by(deleted=False)
    if pf_interface_id:
        query = query.filter_by(parent_id=pf_interface_id)
    else:
        msg = "Physical interface ID is NULL"
        LOG.error(msg)
        raise exception.NotFound(msg)
    query = _paginate_query(query, models.HostInterface, None,
                            ['vf_index'], sort_dir='asc')
    vf_infos = []
    for vf_info in query.all():
        vf_dict = vf_info.to_dict()
        vf_infos.append(vf_dict)
    return vf_infos


@retry
@utils.no_4byte_params
def _update_host_interface_ips_info(context, interface_id, ip_list, session):
    for ip_item in ip_list:
        ip_info = {
            'interface_id': interface_id,
            'ip': ip_item['ip'],
            'netmask': ip_item['netmask'],
            'gateway': ip_item.get('gateway', ''),
            'is_exist': True}
        host_interface_ips_ref = models.HostInterfaceIPs()
        host_interface_ips_ref.update(ip_info)
        _update_values(host_interface_ips_ref, ip_info)
        host_interface_ips_ref.save(session=session)


@retry
@utils.no_4byte_params
def update_host_interface_ips_info(context, interface_id, ip_list,
                                   session=None):
    session = session or get_session()
    query = session.query(models.HostInterfaceIPs).filter_by(
        interface_id=interface_id).filter_by(deleted=False)
    host_interface_ips = query.all()
    if host_interface_ips:
        for host_interface_ip in host_interface_ips:
            host_interface_ip.delete(session=session)

    for ip_item in ip_list:
        ip_info = {
            'interface_id': interface_id,
            'ip': ip_item['ip'],
            'netmask': ip_item['netmask'],
            'gateway': ip_item.get('gateway', ''),
            'is_exist': ip_item['is_exist']}
        host_interface_ips_ref = models.HostInterfaceIPs()
        host_interface_ips_ref.update(ip_info)
        _update_values(host_interface_ips_ref, ip_info)
        host_interface_ips_ref.save(session=session)


@retry
@utils.no_4byte_params
def _update_host_interface_vf_info(context, host_id, pf_interface_id, vf_values, session):
    if vf_values and session:
        if not isinstance(vf_values, list):
            vf_values = list(eval(vf_values))
        for vm_info in vf_values:
            if 'slaves' in vm_info:
                slaves = vm_info.get('slaves', "")
                slaves = slaves.split() if isinstance(slaves, str) else slaves
            if 'index' in vm_info:
                vm_info['vf_index'] = vm_info['index']
            if 'id' in vm_info:
                del vm_info['id']
            vm_info['is_vf'] = True
            vm_info['parent_id'] = pf_interface_id
            vm_info['host_id'] = host_id
            host_interface_ref = models.HostInterface()
            host_interface_ref.update(vm_info)
            _update_values(host_interface_ref, vm_info)
            host_interface_ref.save(session=session)


def _check_component_config_id(component_config_id):
    """
    check if the given project id is valid before executing operations. For
    now, we only check its length. The original purpose of this method is
    wrapping the different behaviors between MySql and DB2 when the project id
    length is longer than the defined length in database model.
    :param component_config_id: The id of the project we want to check
    :return: Raise NoFound exception if given project id is invalid
    """
    if (component_config_id and len(component_config_id) >
            models.ComponentConfig.id.property.columns[0].type.length):
        raise exception.NotFound()


@retry
def _component_config_get(context, component_config_id=None, marker=None,
                          session=None, force_show_deleted=False,
                          condition=None):
    """Get an component_config or raise if it does not exist."""
    if component_config_id is not None:
        _check_component_config_id(component_config_id)
    session = session or get_session()

    query = session.query(models.ComponentConfig).filter_by(deleted=False)
    if component_config_id is not None:
        query = query.filter_by(id=component_config_id)
    if condition:
        for key, value in condition.items():
            if key in ['cluster_id', 'component_id', 'name']:
                query = query.filter(getattr(models.ComponentConfig,
                                             key) == value)
    component_configs = query.all()
    for config in component_configs:
        try:
            component_query = session.query(models.Component).\
                filter_by(id=config.component_id).filter_by(deleted=False)
            component = component_query.one()
        except sa_orm.exc.NoResultFound:
            msg = "No component found with id: %s" % config.component_id
            LOG.error(msg)
            raise exception.NotFound(msg)
        setattr(config, 'name', component.name)

    if component_config_id is not None:
        if not component_configs:
            msg = "No component_config found with id: %s" % component_config_id
            LOG.error(msg)
            raise exception.NotFound(msg)
        return component_configs[0]
    else:
        return component_configs


@retry
@utils.no_4byte_params
def _component_config_update(context, values, component_config_id):
    """
    Used internally by component_config_add and project_update

    :param context: Request context
    :param values: A dict of attributes to set
    :param component_config_id: If None, create the component_config, otherwise, find and update it
    """

    # NOTE(jbresnah) values is altered in this so a copy is needed
    values = values.copy()
    session = get_session()
    with session.begin():
        if component_config_id:
            # Don't drop created_at if we're passing it in...
            _drop_protected_attrs(models.ComponentConfig, values)
            # NOTE(iccha-sethi): updated_at must be explicitly set in case
            #                   only ImageProperty table was modifited
            values['updated_at'] = timeutils.utcnow()
            # Validate fields for projects table. This is similar to what is done
            # for the query result update except that we need to do it prior
            # in this case.
            # TODO(dosaboy): replace this with a dict comprehension once py26
            #                support is deprecated.
            query = session.query(models.ComponentConfig).filter_by(
                id=component_config_id).filter_by(deleted=False)
            updated = query.update(values, synchronize_session='fetch')

            if not updated:
                msg = (_('update component_config_id %s failed') %
                       component_config_id)
                raise exception.Conflict(msg)
        else:
            component_config_ref = models.ComponentConfig()
            component_config_ref.update(values)
            _update_values(component_config_ref, values)
            try:
                component_config_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate(
                    "component_config ID %s already exists!" % values['id'])

            component_config_id = component_config_ref.id
    return _component_config_get(context, component_config_id, session=session)


def component_config_add(context, values):
    """Add a component config from the values dictionary."""
    return _component_config_update(context, values, None)


@retry
def component_config_destroy(context, component_config_id):
    """Destroy the component config or raise if it does not exist."""
    session = get_session()
    with session.begin():
        component_config_ref = _component_config_get(
            context, component_config_id, session=session)
        component_config_ref.delete(session=session)
    return component_config_ref


@retry
def component_config_update(context, component_config_id, values):
    """
    update an component config from the values dictionary.

    :raises NotFound if component config does not exist.
    """
    return _component_config_update(context, values, component_config_id)


@retry
def component_config_detail(context, component_config_id):
    component_config_ref = _component_config_get(context, component_config_id)
    return component_config_ref


@retry
def component_config_list(context, filters=None, **param):
    """
    Get all hosts that match zero or more filters.

    :param filters: dict of filter keys and values. If a 'properties'
                    key is present, it is treated as a dict of key/value
                    filters on the host properties attribute
    :param marker: host id after which to start page
    :param limit: maximum number of hosts to return
    :param sort_key: list of host attributes by which results should be sorted
    :param sort_dir: directions in which results should be sorted (asc, desc)
    """
    filters = filters or {}
    component_config_ref = _component_config_get(context, condition=filters)
    return component_config_ref


@retry
def get_multi_hosts_version_list(context, host_ids, session=None):
    session = session or get_session()
    hosts_version_list = []
    try:
        version_patch_query = session.query(models.VersionPatch.name,
                                            models.VersionPatch.id).\
            filter(models.VersionPatch.deleted == undeleted_flag)
        version_patchs = {}
        for item in version_patch_query.all():
            version_patchs[item.id] = item.name

        version_filter = [
            models.Targets.deleted == undeleted_flag,
            models.HostVersions.deleted == undeleted_flag,
            models.Version.deleted == undeleted_flag,
            models.Targets.id == models.Version.target_id,
            models.HostVersions.version_id == models.Version.id,
            models.HostVersions.host_id.in_(host_ids)]
        query = session.query(models.Targets, models.HostVersions,
                              models.Version).\
            filter(sa_sql.and_(*version_filter)).\
            order_by(models.HostVersions.created_at.desc())
        host_patchs_hash = {}
        for item in query.all():
            version_id = item.Version.id
            patch_id = item.HostVersions.patch_id
            host_id = item.HostVersions.host_id
            if not patch_id:
                hosts_version_list.append({
                    "host_id": host_id,
                    "target": item.Targets.name,
                    "version_id": version_id,
                    "version_name": item.Version.name,
                    "type": item.Version.type,
                    "version": item.Version.version,
                    "patchs": []
                })
            else:
                patch_name = version_patchs[patch_id]
                if host_id not in host_patchs_hash:
                    host_patchs_hash.update({host_id: {}})
                if version_id not in host_patchs_hash[host_id]:
                    host_patchs_hash[host_id].update({version_id: []})
                host_patchs_hash[host_id][version_id].append({
                    "patch_id": patch_id,
                    "patch_name": patch_name,
                    "created_at": item.HostVersions.created_at
                })
        for host_version in hosts_version_list:
            host_id = host_version['host_id']
            version_id = host_version['version_id']
            if not host_patchs_hash.get(host_id, {}).get(version_id, []):
                continue
            host_version['patchs'] = sorted(
                host_patchs_hash[host_id][version_id],
                key=lambda x: x['created_at'],
                reverse=True)
    except sa_orm.exc.NoResultFound:
        msg = "No version found with ID %s" % host_ids
        LOG.debug(msg)
        raise exception.NotFound(msg)
    return hosts_version_list


@retry
def get_hosts_versions(context, session=None):
    session = session or get_session()
    try:
        version_patch_query = session.query(models.VersionPatch.name,
                                            models.VersionPatch.id).\
            filter(models.VersionPatch.deleted == undeleted_flag)
        version_patchs = {}
        for item in version_patch_query.all():
            version_patchs[item.id] = item.name
        version_filter = [
            models.Targets.deleted == undeleted_flag,
            models.HostVersions.deleted == undeleted_flag,
            models.Version.deleted == undeleted_flag,
            models.Host.deleted == undeleted_flag,
            models.Host.id == models.HostVersions.host_id,
            models.Targets.id == models.Version.target_id,
            models.HostVersions.version_id == models.Version.id]
        query = session.query(models.Host.id,
                              models.Host.name,
                              models.Targets,
                              models.HostVersions.host_id,
                              models.HostVersions.version_id,
                              models.HostVersions.patch_id,
                              models.Version).\
            filter(sa_sql.and_(*version_filter)).\
            order_by(models.HostVersions.created_at.desc())
        hosts_verison_map = {}
        hosts_id = []
        for item in query.all():
            if item.id not in hosts_id:
                host_version = {
                    'host_id': item.id,
                    'host_name': item.name,
                    'tecs_version': [],
                    'os_version': [],
                    'dvs_version': [],
                    'clove_version': [],
                    'vsan_version': [],
                    'provider_version': [],
                    'openpalette_version': [],
                    'sdn_version': [],
                    'thirdpkg_version': [],
                    'common_service_version': [],
                    'others_version': [],
                    'daisy_version': []
                }
                hosts_verison_map[item.id] = host_version
                hosts_id.append(item.id)
            version_type_map = {}
            if item.Targets.name == 'daisy':
                if item.patch_id:
                    daisy_version = {
                        "type": "patch",
                        "name": version_patchs[item.patch_id]
                    }
                    hosts_verison_map[item.id]['daisy_version'].append(daisy_version)
                else:
                    daisy_version = {
                        "type": "system", "name": item.Version.name
                    }
                    hosts_verison_map[item.id]['daisy_version'].append(daisy_version)
                hosts_verison_map[item.id]['daisy_version'].sort(
                    key=lambda k: (k.get('type', 0)), reverse=True)
            if item.Targets.name == 'dvs':
                hosts_verison_map[item.id]['dvs_version'].append(
                    item.Version.name)
            if item.Targets.name == 'tecs':
                if item.patch_id:
                    tecs_version = {
                        "type": "patch", "name": version_patchs[item.patch_id]
                    }
                    hosts_verison_map[item.id]['tecs_version'].append(
                        tecs_version)
                else:
                    tecs_version = {
                        "type": "system", "name": item.Version.name
                    }
                    hosts_verison_map[item.id]['tecs_version'].append(
                        tecs_version)
                hosts_verison_map[item.id]['tecs_version'].sort(
                    key=lambda k: (k.get('type', 0)), reverse=True)
            if item.Targets.name == 'os':
                if item.patch_id:
                    os_version = {
                        "type": "patch", "name": version_patchs[item.patch_id]
                    }
                    hosts_verison_map[item.id]['os_version'].append(os_version)
                else:
                    os_version = {"type": "system", "name": item.Version.name}
                    hosts_verison_map[item.id]['os_version'].append(os_version)
                hosts_verison_map[item.id]['os_version'].sort(
                    key=lambda k: (k.get('type', 0)), reverse=True)
            if item.Targets.name in ['provider', 'clove', 'vSAN', 'antivirus']:
                version_type_map = {
                    'provider': 'provider_version',
                    'clove': 'clove_version',
                    'vSAN': 'vsan_version',
                    'antivirus': 'others_version'}
                host_verison_name = version_type_map[item.Targets.name]
                if item.patch_id:
                    os_version = {
                        "type": "patch", "name": version_patchs[item.patch_id]
                    }
                    hosts_verison_map[item.id][host_verison_name].append(
                        os_version)
                else:
                    version_info = {
                        "type": "system",
                        "name": item.Version.name
                    }
                    hosts_verison_map[item.id][host_verison_name].append(
                        version_info)
            if item.Targets.name == 'openpalette':
                if item.patch_id:
                    openpalette_version = {
                        "type": "patch",
                        "name": version_patchs[item.patch_id]
                    }
                    hosts_verison_map[item.id]['openpalette_version'].append(
                        openpalette_version)
                else:
                    openpalette_version = {
                        "type": "system", "name": item.Version.name}
                    hosts_verison_map[item.id]['openpalette_version'].append(
                        openpalette_version)
                hosts_verison_map[item.id]['openpalette_version'].sort(
                    key=lambda k: (k.get('type', 0)), reverse=True)
            if item.Targets.name in ['sdncv', 'psscv', 'psscimg']:
                sdn_version = {
                    "type": "system", "name": item.Version.name
                }
                hosts_verison_map[item.id]['sdn_version'].append(sdn_version)
            if item.Targets.name == 'thirdpkg':
                if item.patch_id:
                    thirdpkg_version = {
                        "type": "patch",
                        "name": version_patchs[item.patch_id]
                    }
                    hosts_verison_map[item.id]['thirdpkg_version'].append(
                        thirdpkg_version)
                else:
                    thirdpkg_version = {
                        "type": "system", "name": item.Version.name
                    }
                    hosts_verison_map[item.id]['thirdpkg_version'].append(
                        thirdpkg_version)
                hosts_verison_map[item.id]['thirdpkg_version'].sort(
                    key=lambda k: (k.get('type', 0)), reverse=True)
            if item.Targets.name == 'common_service':
                if item.patch_id:
                    common_service_version = {
                        "type": "patch",
                        "name": version_patchs[item.patch_id]
                    }
                    hosts_verison_map[item.id]['common_service_version'].\
                        append(common_service_version)
                else:
                    common_service_version = {
                        "type": "system", "name": item.Version.name
                    }
                    hosts_verison_map[item.id]['common_service_version']\
                        .append(common_service_version)
                hosts_verison_map[item.id]['common_service_version'].sort(
                    key=lambda k: (k.get('type', 0)), reverse=True)
    except sa_orm.exc.NoResultFound:
        msg = "No host version found"
        LOG.debug(msg)
        raise exception.NotFound(msg)
    return hosts_verison_map


@retry
def _get_sort_host_version_member(context, filters, session, order_by=None):
    """
    Fetch an HostVersion entity by id.
    """

    if not order_by:
        query = session.query(models.HostVersions).filter_by(deleted=False). \
            order_by(models.HostVersions.updated_at.desc())
    else:
        query = session.query(models.HostVersions).filter_by(deleted=False). \
            order_by(eval('models.%s' % order_by))

    if filters.get('id'):
        query = query.filter_by(id=filters['id'])
    if filters.get('host_id'):
        query = query.filter_by(host_id=filters['host_id'])
    if filters.get('version_id'):
        query = query.filter_by(version_id=filters['version_id'])
    if filters.get('patch_id'):
        query = query.filter_by(patch_id=filters['patch_id'])
    refs = query.all()
    for ref in refs:
        if ref.version_id:
            version = _version_get(context, ref.version_id)
            targets = target_get(context, version.target_id)
            if len(targets) != 1:
                msg = "%s targets found with target_id: %s, version_id: %s. " \
                      "Data is:\n%s" % (len(targets), ref.target_id,
                                        version.version_id, targets)
                LOG.error(msg)
                raise exception.Invalid(msg)
            target = targets[0]
            setattr(ref, 'version_name', version.name)
            setattr(ref, 'target', target['name'])
            setattr(ref, 'type', version.type)
        else:
            setattr(ref, 'version_name', '')
            setattr(ref, 'target', '')
            setattr(ref, 'type', '')
        if ref.patch_id:
            patch = _version_patch_get(context, ref.patch_id)
            setattr(ref, 'patch_name', patch.name)
        else:
            setattr(ref, 'patch_name', '')
    if filters.get('target_name'):
        refs = [ref for ref in refs if ref.target == filters['target_name']]
    return refs


@retry
def get_sort_host_version_patch(context, host_id, target_name, session=None):
    session = session or get_session()
    sql = "select host_versions.id, host_versions.patch_id, host_versions.version_id, " \
          "versions.name as version_name, versions.type as type, " \
          "host_versions.deleted from host_versions, " \
          "versions, targets where host_versions.version_id = versions.id and " \
          "versions.target_id = targets.id and host_versions.host_id = '%s'" \
          " and targets.name='%s' order by host_versions.updated_at desc" % \
          (host_id, target_name)
    refs = session.execute(text(sql)).fetchall()
    host_versions, host_patches = [], []
    for ref in refs:
        ref_dict = dict(ref._mapping)
        if ref_dict['deleted']:
            continue
        if ref_dict['patch_id']:
            patch = _version_patch_get(context, ref_dict['patch_id'])

            ref_dict.update({'patch_name': patch.name})
            host_patches.append(ref_dict)
        else:
            host_versions.append(ref_dict)
    if host_versions and len(host_versions) != 1:
        msg = "There must be one and only one host version member, " \
              "but %s found with target: %s, host_id: %s: " \
              "Data is:\n%s" % (len(host_versions), target_name,
                                host_id, host_versions)
        LOG.error(msg)
        raise exception.Invalid(msg)
    return host_versions, host_patches


@retry
def _create_host_version_member(context, values, session=None):
    """Create an HostVersion object."""
    session = session or get_session()
    ref = models.HostVersions()
    _update_values(ref, values)
    ref.save(session=session)
    return ref.to_dict()


@retry
def get_host_version_member(context, filters, session=None, order_by=None):
    session = session or get_session()
    refs = _get_sort_host_version_member(context, filters, session,
                                         order_by=order_by)
    members = [ref.to_dict() for ref in refs]
    return members


@retry
def is_version_patch_used(context, filters, session=None):
    session = session or get_session()
    query = session.query(models.HostVersions).filter_by(deleted=False)
    if filters.get('version_id'):
        query = query.filter_by(version_id=filters['version_id'])
    if filters.get('patch_id'):
        query = query.filter_by(patch_id=filters['patch_id'])
    refs = query.all()
    return len(refs) > 0


@retry
def get_host_current_version_patch(context, host_id, target_name,
                                   session=None):
    host_versions, host_patches = get_sort_host_version_patch(
        context, host_id, target_name, session)
    values = {'version_id': '', 'version_name': '', 'patch_id': '',
              'patch_name': '', 'type': '', 'host_id': host_id, 'patches': []}
    # only one if host has version
    if host_versions:
        version = host_versions[0]
        patches = [patch for patch in host_patches
                   if version['version_id'] == patch['version_id']]
        if patches:
            # patches already sorted by created_at of host_versions desc,
            # so the first one is latest.
            values.update(patches[0])
            values.update({'patches': patches})
        else:
            values.update(version)
    return values


@retry
def get_host_current_version_patch_v2(
        context, host_id, target_name, file_type="", session=None):
    host_versions, host_patches = get_sort_host_version_patch_v2(
        context, host_id, target_name, file_type, session)
    values = {'version_id': '', 'version_name': '', 'patch_id': '',
              'patch_name': '', 'type': '', 'host_id': host_id}
    # only one if host has version
    if host_versions:
        version = host_versions[0]
        patches = [patch for patch in host_patches
                   if version['version_id'] == patch['version_id']]
        if patches:
            # patches already sorted by created_at of host_versions desc,
            # so the first one is latest.
            values.update(patches[0])
        else:
            values.update(version)
    return values


@retry
def _update_host_version_member(context, member_id, values, session=None):
    session = session or get_session()
    filters = {'id': member_id}
    refs = _get_sort_host_version_member(context, filters, session)
    if len(refs) != 1:
        data = [ref.to_dict() for ref in refs]
        msg = "%s host version members found with ID %s. Data is:\n%s" % \
              (len(refs), member_id, data)
        LOG.error(msg)
        raise exception.NotFound(msg)
    ref = refs[0]
    if values.get("patch_id"):
        values.update({"updated_at": timeutils.utcnow()})
    _update_values(ref, values)
    ref.save(session=session)
    return ref.to_dict()


@retry
def delete_host_version_member(context, filters, session=None):
    """Delete HostVersion object."""
    if filters.get('id') or filters.get('host_id') or \
            filters.get('version_id') or filters.get('target_name') \
            or filters.get('patch_id'):
        session = session or get_session()
        result = _get_sort_host_version_member(context, filters, session)
        for host_version_member in result:
            host_version_member.delete(session=session)
    else:
        msg = "No host id or id or version_id input."
        LOG.error(msg)
        raise exception.Invalid(msg)


@retry
def delete_host_version_patchs_member(context, filters):
    """Delete HostVersion object."""
    session = get_session()
    with session.begin():
        if filters.get('id') or filters.get('host_id') or \
                filters.get('version_id') or filters.get('target_name'):
            if filters.get('patch_id'):
                del filters['patch_id']
            result = _get_sort_host_version_member(context, filters, session)
            for host_version_member in result:
                if host_version_member.patch_id:
                    host_version_member.delete(session=session)
        else:
            msg = "No host id or id or version_id or target_name input."
            LOG.error(msg)
            raise exception.Invalid(msg)


@retry
def set_host_version(context, host_id, version_id, patch_id=''):
    session = get_session()
    val = {}
    filters = {'host_id': host_id, 'version_id': version_id}
    version = _version_get(context, version_id)
    targets = target_get(context, version.target_id)
    if len(targets) != 1:
        msg = "%s targets found with target_id: %s, version_id: %s. " \
              "Data is:\n%s" % (len(targets), version.target_id,
                                version_id, targets)
        LOG.error(msg)
        raise exception.Invalid(msg)
    target = targets[0]
    if target['name'] in ('thirdpkg'):
        file_type = version.type
        host_versions, host_patches = get_sort_host_version_patch_v2(
            context, host_id, target['name'],
            file_type=file_type, session=session)
    else:
        host_versions, host_patches = get_sort_host_version_patch(
            context, host_id, target['name'], session)
    if not host_versions:
        val = _create_host_version_member(context, filters, session)
    else:
        # only one if host has version
        host_version = host_versions[0]
        val = _update_host_version_member(context, host_version['id'],
                                          filters, session)
    if patch_id:
        filters['patch_id'] = patch_id
        refs = _get_sort_host_version_member(context, filters, session)
        if not refs:
            val = _create_host_version_member(context, filters, session)
        else:
            val = _update_host_version_member(context, refs[0].id,
                                              filters, session)
    return val


@retry
def target_status_update_by_host(context, host_id, target_id, values):
    """Add the target_status."""
    update_hwinfo_change(context)
    session = get_session()
    with session.begin():
        target_status_ref = session.query(models.TargetStatus).\
            filter_by(host_id=host_id).filter_by(target_id=target_id).\
            filter_by(deleted=False).first()
        if not target_status_ref:
            target_status_ref = models.TargetStatus()
            target_status_ref.update({'host_id': host_id,
                                      'target_id': target_id})
        values['updated_at'] = timeutils.utcnow()
        if values.get("status"):
            # new status change need update last_status
            if values.get("status") != target_status_ref.status:
                values['last_status'] = target_status_ref.status
        target_status_ref.update(values)
        target_status_ref.save(session=session)
    return target_status_ref


@retry
def target_status_set_by_hosts(context, hosts_id, target_id, target_status):
    """Add the target_status."""
    update_hwinfo_change(context)
    session = get_session()
    with session.begin():
        hosts_status_ref = session.query(models.TargetStatus).\
            filter_by(deleted=False).\
            filter_by(target_id=target_id).\
            filter(models.TargetStatus.host_id.in_(hosts_id)).all()
        hosts_ref_dict = {}
        for host_ref in hosts_status_ref:
            hosts_ref_dict[host_ref['host_id']] = host_ref
        exist_hosts_id = hosts_ref_dict.keys()
        now_time = timeutils.utcnow()
        for host_id in hosts_id:
            if host_id in exist_hosts_id:
                target_status_ref = hosts_ref_dict[host_id]
            else:
                target_status_ref = models.TargetStatus()
                target_status_ref.update({'host_id': host_id,
                                          'target_id': target_id})
            target_status['updated_at'] = now_time
            if target_status.get("status"):
                # new status change need update last_status
                if target_status.get("status") != target_status_ref.status:
                    target_status['last_status'] = target_status_ref.status
            target_status_ref.update(target_status)
            target_status_ref.save(session=session)


@retry
def dispatch_version_update_by_host(context, values):
    """Add the target_status."""
    session = get_session()
    with session.begin():
        dispatch_status_ref = session.query(models.DispatchVersionStatus).\
            filter_by(version_id=values['version_id']).\
            filter_by(host_id=values['host_id']).\
            filter_by(deleted=False).first()
        if not dispatch_status_ref:
            dispatch_status_ref = models.DispatchVersionStatus()

        values['updated_at'] = timeutils.utcnow()
        dispatch_status_ref.update(values)
        dispatch_status_ref.save(session=session)
    return dispatch_status_ref


@retry
def target_status_update(context, id, values):
    values = copy.deepcopy(values)
    session = get_session()
    with session.begin():
        target_status_ref = session.query(models.TargetStatus).\
            filter_by(id=id).filter_by(deleted=False).first()
        target_name = values.pop('target_name', None)
        if not target_status_ref:
            targets = session.query(models.Targets).filter_by(
                name=target_name).filter_by(deleted=False).all()
            if not targets:
                raise Exception('target_name %s not exist' % target_name)
            target_status_ref = models.TargetStatus()
            values['target_id'] = targets[0].id
            values['id'] = id
            target_status_ref.update(values)
            target_status_ref.save()
            return target_status_ref
        values['updated_at'] = timeutils.utcnow()
        values['last_status'] = target_status_ref.status
        target_status_ref.update(values)
        target_status_ref.save(session=session)

    return target_status_ref


@retry
def target_status_get(context, filters, session=None):
    """Get target status by filters(dict)"""
    session = session or get_session()
    try:
        target_filter = [models.Targets.deleted == undeleted_flag,
                         models.TargetStatus.deleted == undeleted_flag,
                         models.TargetStatus.target_id == models.Targets.id]
        query = session.query(models.TargetStatus, models.Targets.name)\
            .filter(sa_sql.and_(*target_filter))
        if filters.get("id"):
            query = query.filter_by(id=filters.get("id"))
        if filters.get("host_id"):
            query = query.filter_by(host_id=filters.get("host_id"))
        if filters.get("target_id"):
            query = query.filter_by(target_id=filters.get("target_id"))
        if filters.get("hosts_id"):
            query = query.filter(
                models.TargetStatus.host_id.in_(filters.get("hosts_id")))
        if filters.get("status"):
            query = query.filter_by(status=filters.get("status"))
        if filters.get("sub_status"):
            query = query.filter_by(sub_status=filters.get("sub_status"))

        res = query.all()
        target_status = []
        for item in res:
            status = item[0].to_dict()
            status['target'] = item[1]
            if status["progress"] is None:
                status["progress"] = 0
            if status["messages"] is None:
                status["messages"] = ''
            target_status.append(status)

    except sa_orm.exc.NoResultFound:
        msg = "No target_status found with ID filters"
        LOG.debug(msg)
        raise exception.NotFound(msg)

    return target_status


@retry
def get_multi_hosts_dispatch_status_list(context, host_ids, session=None):
    session = session or get_session()
    dispatch_status_list = []
    try:
        status_filter = [
            models.Version.deleted == undeleted_flag,
            models.DispatchVersionStatus.deleted == undeleted_flag,
            models.Version.id == models.DispatchVersionStatus.version_id,
            models.DispatchVersionStatus.host_id.in_(host_ids)]
        query = session.query(
            models.Version.name,
            models.DispatchVersionStatus.version_id,
            models.DispatchVersionStatus.host_id,
            models.DispatchVersionStatus.status,
            models.DispatchVersionStatus.progress,
            models.DispatchVersionStatus.messages,
            models.DispatchVersionStatus.created_at,
            models.DispatchVersionStatus.updated_at,
            models.DispatchVersionStatus.add_info
        ). \
            filter(sa_sql.and_(*status_filter))
        for item in query.all():
            dispatch_status_list.append({
                "version_id": item.version_id,
                "version_name": item.name,
                "host_id": item.host_id,
                "status": item.status,
                "progress": item.progress or 0,
                "messages": item.messages or '',
                "created_at": item.created_at,
                "updated_at": item.updated_at,
                "add_info": item.add_info
            })

        status_filter = [
            models.VersionPatch.deleted == undeleted_flag,
            models.DispatchVersionStatus.deleted == undeleted_flag,
            models.VersionPatch.id == models.DispatchVersionStatus.version_id,
            models.DispatchVersionStatus.host_id.in_(host_ids)]
        query = session.query(
            models.VersionPatch.name,
            models.DispatchVersionStatus.version_id,
            models.DispatchVersionStatus.host_id,
            models.DispatchVersionStatus.status,
            models.DispatchVersionStatus.progress,
            models.DispatchVersionStatus.messages,
            models.DispatchVersionStatus.created_at,
            models.DispatchVersionStatus.updated_at,
            models.DispatchVersionStatus.add_info). \
            filter(sa_sql.and_(*status_filter))
        for item in query.all():
            dispatch_status_list.append({
                "version_id": item.version_id,
                "version_name": item.name,
                "host_id": item.host_id,
                "status": item.status,
                "progress": item.progress or 0,
                "messages": item.messages or '',
                "created_at": item.created_at,
                "updated_at": item.updated_at,
                "add_info": item.add_info
            })
    except sa_orm.exc.NoResultFound:
        msg = "No status found with ID %s" % host_ids
        LOG.debug(msg)
        raise exception.NotFound(msg)
    return dispatch_status_list


def get_sorted_version_history_list_by_type(version_history_list):
    version_type_hash = {}
    for version_history in version_history_list:
        version_type = version_history['version_type']
        if version_type in version_type_hash:
            version_type_hash[version_type].append(version_history)
        else:
            version_type_hash[version_type] = [version_history]
    for version_type, version_list in version_type_hash.items():
        version_type_hash[version_type] = sorted(
            version_list, key=lambda item: item["updated_at"], reverse=True)
    return version_type_hash


@retry
def get_multi_hosts_version_history_list(context, host_ids, session=None):
    session = session or get_session()
    version_history_list = []
    try:
        query = session.query(
            models.HostVersionHistory, models.Version).filter(
            models.HostVersionHistory.deleted == False).filter(    # noqa
            models.HostVersionHistory.host_id.in_(host_ids)).filter(
            models.HostVersionHistory.version_id == models.Version.id)
        for item in query.all():
            version_history_list.append({
                "host_id": item.HostVersionHistory.host_id,
                "version_type": item.HostVersionHistory.type,
                "version_id": item.HostVersionHistory.version_id,
                "has_rollback": item.HostVersionHistory.has_rollback,
                "target_version_id": item.HostVersionHistory.target_version_id,
                "version_name": item.Version.name,
                "updated_at": item.HostVersionHistory.updated_at})
    except sa_orm.exc.NoResultFound:
        msg = "No version history found with ID %s" % host_ids
        LOG.debug(msg)
    return version_history_list


@retry
def get_multi_hosts_status_list(context, host_ids, session=None):
    session = session or get_session()
    hosts_status = []
    try:
        status_filter = [
            models.Targets.deleted == undeleted_flag,
            models.TargetStatus.deleted == undeleted_flag,
            models.Targets.id == models.TargetStatus.target_id,
            models.TargetStatus.host_id.in_(host_ids)]
        query = session.query(
            models.Targets.name, models.TargetStatus.target_id,
            models.TargetStatus.host_id, models.TargetStatus.type,
            models.TargetStatus.status, models.TargetStatus.progress,
            models.TargetStatus.messages, models.TargetStatus.created_at,
            models.TargetStatus.updated_at,
            models.TargetStatus.sub_status,
            models.TargetStatus.add_info). \
            filter(sa_sql.and_(*status_filter))
        for item in query.all():
            hosts_status.append({
                "target": item.name,
                "target_id": item.target_id,
                "host_id": item.host_id,
                "type": item.type,
                "status": item.status,
                "progress": item.progress or 0,
                "messages": item.messages or '',
                "created_at": item.created_at,
                "updated_at": item.updated_at,
                "sub_status": item.sub_status,
                "add_info": item.add_info})
    except sa_orm.exc.NoResultFound:
        msg = "No status found with ID %s" % host_ids
        LOG.debug(msg)
        raise exception.NotFound(msg)
    return hosts_status


@retry
def target_status_delete(context, id):
    """Delete the target_status by id."""
    session = get_session()
    with session.begin():
        target_status_ref = session.query(models.TargetStatus).\
            filter_by(id=id).filter_by(deleted=False).first()
        if target_status_ref:
            target_status_ref.update({"deleted": True,
                                      "deleted_at": timeutils.utcnow()})
            target_status_ref.save(session=session)

    return target_status_ref


@retry
def target_status_delete_by_host(context, host_id, target_id=None):
    """Delete the target_status by host_id."""
    session = get_session()
    with session.begin():
        _target_status_delete(context, session, host_id, target_id=target_id)


def _target_status_delete(context, session, host_id, target_id=None):
    query = session.query(models.TargetStatus).\
        filter_by(host_id=host_id).filter_by(deleted=False)
    if target_id:
        query = query.filter_by(target_id=target_id)
    target_status_refs = query.all()
    for target_status_ref in target_status_refs:
        target_status_ref.update({"deleted": True,
                                  "deleted_at": timeutils.utcnow()})
        target_status_ref.save(session=session)

    return target_status_refs


@retry
def target_status_item_delete(context, host_id, target_name, session=None):
    session = session or get_session()
    targets = target_get(context, name=target_name, session=session)
    if targets:
        target_id = targets[0].get('id')
        _target_status_delete(context, session, host_id,
                              target_id=target_id)


@retry
def delete_hosts_target_status_by_target_id(host_id, target_id, session=None,
                                            force_show_deleted=False):
    session = session or get_session()

    try:
        with session.begin():
            query = session.query(models.TargetStatus)

            if not force_show_deleted:
                query = query.filter_by(deleted=False)
            query = query.filter_by(host_id=host_id).\
                filter_by(target_id=target_id)
            query.delete(synchronize_session='fetch')
    finally:
        session.close()


@retry
def target_get(context, id=None, name=None, target_version=False, session=None):
    """
    Get target status by filters(dict)
    param: target_version    get target which support version management
    """
    session = session or get_session()
    try:
        query = session.query(models.Targets).filter_by(deleted=False)
        if id:
            query = query.filter_by(id=id)
        if name:
            query = query.filter_by(name=name)
        if target_version:
            query = query.filter_by(target_version=True)

        targets = query.all()
        targets = [tar.to_dict() for tar in targets]
    except sa_orm.exc.NoResultFound:
        msg = "No target_status found with ID filters"
        LOG.debug(msg)
        raise exception.NotFound(msg)

    return targets


@retry
def get_file_types(context, targets):
    """
    :param targets: [{}]
    :return: [{'name':'os','file_type':[{'name': 'vm image', 'label': 'OS,'can_dispatch': False}],'id':'...'},]
    """
    session = get_session()
    resp = []
    for target in targets:
        file_types = session.query(models.VersionConfig).\
            filter_by(deleted=False, target_id=target.get('id')).all()
        data = {'name': target.get('name'), 'id': target.get(
            'id'), 'label': target.get('label')}
        file_type_list = []
        for file_type in file_types:
            tmp = dict(name=file_type.file_type,
                       can_dispatch=file_type.dispatch_toggle)
            file_type_list.append(tmp)
        data['file_type'] = file_type_list
        resp.append(data)
    return resp


@retry
def get_version_config(context, filters=None):
    session = get_session()
    filters = filters or {}
    resp = []
    refs = session.query(models.VersionConfig).filter_by(deleted=False)
    if filters.get('target_id'):
        refs.filter_by(target_id=filters['target_id'])

    for ref in refs.all():
        targets = target_get(context, id=ref.target_id)
        setattr(ref, 'target_name', targets[0]['name'])
        resp.append(ref.to_dict())
    return resp


@retry
def version_config_add(context, version_config):
    """Add version config"""
    values = version_config.copy()
    if not values or not values.get('file_type'):
        raise exception.Invalid()
    session = get_session()
    with session.begin():
        targets = session.query(models.VersionConfig).filter_by(
            file_type=values['file_type']).filter_by(deleted=False).all()
        if targets:
            return [tar.to_dict() for tar in targets]
        target_ref = models.VersionConfig()
        target_ref.update(values)
        _update_values(target_ref, values)
        try:
            target_ref.save(session=session)
        except db_exception.DBDuplicateEntry:
            raise exception.Duplicate("target ID %s already exists!"
                                      % target_ref.id)
    return target_get(context, target_ref.id)


@retry
def target_add(context, target_values):
    """Add target"""
    update_hwinfo_change(context)
    values = target_values.copy()
    if not values or not values.get('name'):
        raise exception.Invalid()
    session = get_session()
    with session.begin():
        targets = session.query(models.Targets).filter_by(
            name=values['name']).filter_by(deleted=False).all()
        if targets:
            return [tar.to_dict() for tar in targets]
        target_ref = models.Targets()
        target_ref.update(values)
        _update_values(target_ref, values)
        try:
            target_ref.save(session=session)
        except db_exception.DBDuplicateEntry:
            raise exception.Duplicate("target ID %s already exists!"
                                      % target_ref.id)
    return target_get(context, target_ref.id)


@retry
def target_destroy(context, target_id, session=None):
    session = session or get_session()
    session.query(models.Targets).filter_by(
        id=target_id).filter_by(deleted=False).delete()


@retry
def _logical_volume_get(context, filters, session=None):
    """Get an logical volume or raise if it does not exist."""
    session = session or get_session()

    query = session.query(models.LogicalVolume).filter_by(deleted=False)
    if filters.get('id'):
        query = query.filter_by(id=filters['id'])
    if filters.get('host_id') and filters.get('name'):
        query = query.filter_by(host_id=filters['host_id']).filter_by(
            name=filters['name'])
    if filters.get('host_id'):
        query = query.filter_by(host_id=filters['host_id'])
    logical_volumes = query.all()
    if filters.get('id'):
        if len(logical_volumes) != 1:
            msg = "%s logical volume found with id: %s" % \
                  (len(logical_volumes), filters['id'])
            LOG.error(msg)
            raise exception.Invalid(msg)
    return logical_volumes


@retry
def _get_all_same_target_versions(context, version_id, session=None):
    session = session or get_session()
    try:
        version = session.query(models.Version).\
            filter_by(id=version_id).filter_by(deleted=False).first()
        all_version = session.query(models.Version).\
            filter_by(target_id=version.target_id).\
            filter_by(deleted=False).all()
    except sa_orm.exc.NoResultFound:
        msg = "No version found with ID %s" % version_id
        LOG.debug(msg)
        raise exception.NotFound(msg)
    return [ver.to_dict() for ver in all_version]


@retry
@utils.no_4byte_params
def _logical_volume_update(context, values, logical_volume_id):
    """
    Used internally by logical_volume_add and logical_volume_update

    :param context: Request context
    :param values: A dict of attributes to set
    :param logical_volume_id: If None, create the logical_volume,
    otherwise, find and update it
    """
    values = values.copy()
    session = get_session()
    with session.begin():
        if logical_volume_id:
            _drop_protected_attrs(models.LogicalVolume, values)
            values['updated_at'] = timeutils.utcnow()
            query = session.query(models.LogicalVolume).filter_by(
                id=logical_volume_id).filter_by(deleted=False)
            updated = query.update(values, synchronize_session='fetch')

            if not updated:
                msg = (_('update logical_volume_id %s failed') %
                       logical_volume_id)
                raise exception.Conflict(msg)
        else:
            logical_volume_ref = models.LogicalVolume()
            logical_volume_ref.update(values)
            _update_values(logical_volume_ref, values)
            try:
                logical_volume_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate(
                    "logical_volume ID %s already exists!" % values['id'])

            logical_volume_id = logical_volume_ref.id
    lv = _logical_volume_get(context, {'id': logical_volume_id}, session)
    return lv[0].to_dict()


def logical_volume_add(context, values):
    """Add a logical volume from the values dictionary."""
    return _logical_volume_update(context, values, None)


@retry
def del_cluster_version_patch(context, cluster_id, version_id, patch_id):
    session = get_session()
    with session.begin():
        version = _version_get(context, version_id)
        target_id = version.target_id
        cluster_version_ref = session.query(models.ClusterVersions). \
            filter_by(cluster_id=cluster_id). \
            filter_by(target_id=target_id). \
            filter_by(version_id=version_id). \
            filter_by(patch_id=patch_id). \
            filter_by(deleted=False).all()
        for ref in cluster_version_ref:
            ref.delete(session=session)


@retry
def cluster_version_update(context, cluster_id, version_id, patch_id=None):
    """Update cluster version."""
    session = get_session()
    with session.begin():
        version = _version_get(context, version_id)
        target_id = version.target_id

        if patch_id:
            patch = _version_patch_get(context, patch_id)
            if version_id not in patch.version_ids:
                msg = 'patch %s is not for version %s' % (patch_id, version_id)
                LOG.error(msg)
                raise exception.Invalid(msg)
            cluster_version_ref = session.query(models.ClusterVersions). \
                filter_by(cluster_id=cluster_id). \
                filter_by(target_id=target_id). \
                filter_by(version_id=version_id). \
                filter_by(patch_id=patch_id). \
                filter_by(deleted=False).first()
            if not cluster_version_ref:
                cluster_version_ref = session.query(models.ClusterVersions). \
                    filter_by(cluster_id=cluster_id). \
                    filter_by(target_id=target_id). \
                    filter_by(version_id=version_id). \
                    filter_by(deleted=False).first()
            cluster_version_ref = (cluster_version_ref
                                   or models.ClusterVersions())
        else:
            cluster_version_ref = session.query(models.ClusterVersions). \
                filter_by(cluster_id=cluster_id). \
                filter_by(target_id=target_id). \
                filter_by(deleted=False).all()
            for ref in cluster_version_ref:
                if ref.patch_id:
                    ref.delete(session=session)

            cluster_version_ref = session.query(models.ClusterVersions). \
                filter_by(cluster_id=cluster_id). \
                filter_by(target_id=target_id). \
                filter_by(deleted=False).first()
            cluster_version_ref = (cluster_version_ref
                                   or models.ClusterVersions())

        values = dict()
        values['updated_at'] = timeutils.utcnow()
        values['cluster_id'] = cluster_id
        values['version_id'] = version_id
        values['patch_id'] = patch_id
        values['target_id'] = target_id
        cluster_version_ref.update(values)
        cluster_version_ref.save(session=session)

        return cluster_version_ref.to_dict()


@retry
def logical_volume_delete(context, filters):
    """Destroy the logical volume or raise if it does not exist."""
    session = get_session()
    _logical_volume_delete(context, session, filters)


def _logical_volume_delete(context, session, filters):
    logical_volume_refs = _logical_volume_get(context, filters, session)
    for ref in logical_volume_refs:
        ref.delete(session=session)


@retry
def get_cluster_version(context, cluster_id, target_id, session=None):
    """Get cluster version by target """
    session = session or get_session()
    version = {}
    try:
        cluster_version = session.query(models.ClusterVersions).\
            filter_by(cluster_id=cluster_id).filter_by(target_id=target_id).\
            filter_by(deleted=False).order_by(
            models.ClusterVersions.updated_at.desc()).first()
        if cluster_version:
            version = session.query(models.Version).\
                filter_by(id=cluster_version.version_id).\
                filter_by(deleted=False).first()
            if version:
                version = version.to_dict()
            if cluster_version.patch_id:
                patch_version = _version_patch_get(
                    context, cluster_version.patch_id)
                version.update({
                    'patch_id': patch_version.id,
                    'patch_name': patch_version.name
                })
    except sa_orm.exc.NoResultFound:
        msg = "No default version found with target ID %s" % target_id
        LOG.debug(msg)
        raise exception.NotFound(msg)
    return version


@retry
def logical_volume_update(context, logical_volume_id, values):
    """
    update an logical volume from the values dictionary.

    :raises NotFound if component config does not exist.
    """
    return _logical_volume_update(context, values, logical_volume_id)


@retry
def cluster_version_delete(context, cluster_id=None, version_id=None,
                           target_id=None):
    """Delete the cluster_versions by cluster_id."""
    session = get_session()
    with session.begin():
        query = session.query(models.ClusterVersions).filter_by(deleted=False)
        if cluster_id:
            query = query.filter_by(cluster_id=cluster_id)
        if version_id:
            query = query.filter_by(version_id=version_id)
        if target_id:
            query = query.filter_by(target_id=target_id)
        cluster_version_refs = query.all()
        for cluster_version_ref in cluster_version_refs:
            cluster_version_ref.delete(session=session)


def logical_volume_detail(context, logical_volume_id):
    ref = _logical_volume_get(context, {'id': logical_volume_id})
    return ref[0].to_dict()


@retry
def version_get_by_target(context, target_id, session=None):
    """Get all versions by target id """
    session = session or get_session()
    try:
        versions = session.query(models.Version).\
            filter_by(target_id=target_id).filter_by(deleted=False).\
            order_by(models.Version.created_at.asc()).all()
    except sa_orm.exc.NoResultFound:
        msg = "No version found with target ID %s" % target_id
        LOG.debug(msg)
        raise exception.NotFound(msg)

    return [ver.to_dict() for ver in versions]


@retry
def logical_volume_list(context, filters):
    """
    Get all logical volumes that match zero or more filters.

    :param filters: dict of filter keys and values. If a 'properties'
                    key is present, it is treated as a dict of key/value
                    filters on the host properties attribute
    """
    logical_volume_refs = _logical_volume_get(context, filters)
    return [ref.to_dict() for ref in logical_volume_refs]


@retry
def get_dvs_detail(context, cluster_id, session=None):
    session = session or get_session()
    cluster_ref = {}
    try:
        # get cluster info
        cluster_sql = "select * from clusters where id='%s' and deleted=%s" % \
                      (cluster_id, _SQL_UNDELETED_FLAG)
        cluster_ref = session.execute(cluster_sql).first()
        if not cluster_ref:
            return None
        cluster_ref = dict(cluster_ref._mapping)

        # get cluster host info
        hosts_sql = "select * from hosts where id in " \
                    "(select host_id from cluster_hosts where " \
                    "cluster_id='%s' and deleted=%s) and deleted=%s" % \
                    (cluster_id, _SQL_UNDELETED_FLAG, _SQL_UNDELETED_FLAG)
        hosts_ref = session.execute(hosts_sql).fetchall()
        cluster_ref["hosts"] = [dict(host._mapping) for host in hosts_ref]

        # get cluster network info
        networks_sql = "select * from networks " \
                       "where cluster_id='%s' and deleted=%s" % (
                           cluster_id, _SQL_UNDELETED_FLAG)
        networks_ref = session.execute(networks_sql).fetchall()
        cluster_ref["networks"] = [
            dict(network._mapping) for network in networks_ref]

        # get host interfaces info
        for host in cluster_ref["hosts"]:
            host_interfaces_sql = \
                "select * from host_interfaces where " \
                "host_id='%s' and deleted=%s" % (host.get("id"),
                                                 _SQL_UNDELETED_FLAG)
            host_interfaces_ref = \
                session.execute(host_interfaces_sql).fetchall()
            host_interfaces_ref = \
                [dict(interface._mapping) for interface in host_interfaces_ref]
            host["interfaces"] = _deal_interface_vf(host_interfaces_ref)

            # get interface assigned networks
            for interface in host["interfaces"]:
                assigned_networks_sql = \
                    "select * from assigned_networks where " \
                    "interface_id='%s' and deleted=%s" % (
                        interface.get("id"), _SQL_UNDELETED_FLAG)
                interface_assigned_networks_ref = \
                    session.execute(assigned_networks_sql).fetchall()
                if interface_assigned_networks_ref:
                    interface["assigned_networks"] = \
                        [dict(assign_net._mapping) for
                         assign_net in interface_assigned_networks_ref]

        # get network ip ranges
        for net in cluster_ref["networks"]:
            ip_ranges_sql = "select * from ip_ranges where network_id='%s' " \
                            "and deleted=%s" % (net.get("id"),
                                                _SQL_UNDELETED_FLAG)
            ip_ranges_ref = session.execute(ip_ranges_sql).fetchall()
            net["ip_ranges"] = [
                dict(ip_range._mapping) for ip_range in ip_ranges_ref]

    except Exception as e:
        LOG.exception(str(e))
        raise

    return cluster_ref


def _deal_interface_vf(host_interfaces):
    if host_interfaces:
        pf_interfaces = [interface for interface in host_interfaces
                         if not interface["is_vf"]]
        for pf_inter in pf_interfaces:
            if pf_inter.get("is_support_vf"):
                vf_inters = [interface for interface in host_interfaces
                             if interface["parent_id"] == pf_inter["id"]]
                pf_inter["vf"] = sorted(vf_inters, key=lambda x: x["vf_index"])

        return pf_interfaces


@retry
def network_info_get(context, session=None, filters=None):
    session = session or get_session()
    try:
        if not filters:
            cluster_filter = [
                models.Cluster.deleted == undeleted_flag,
                models.Cluster.type == "TECS"]
            cluster_id = session.query(models.Cluster.id).filter(
                sa_sql.and_(*cluster_filter)).first()
            network_filter = {'cluster_id': cluster_id[0],
                              'deleted': False}
        else:
            network_filter = filters
        query_nets = \
            session.query(models.Network).filter_by(**network_filter).all()
        networks = []
        for network in query_nets:
            network_dict = network.to_dict()

            # Add ip_ranges info
            ip_range_list = []
            ip_ranges = get_network_ip_range(context, network_dict['id'])
            ip_range_list = config_ip_ranges(ip_ranges)
            network_dict['ip_ranges'] = ip_range_list

            # Add vips info
            vips = session.query(models.Vip.vip,
                                 models.Vip.domain_name,
                                 models.Role.name).\
                filter(models.Vip.deleted == undeleted_flag).\
                filter(models.Vip.network_id == network_dict['id']).\
                filter(models.Vip.role_id == models.Role.id).all()

            columns = ["vip", "domain_name", "role_name"]
            vip_dict_list = []
            for vip in vips:
                vip_dict = {}
                for index, value in enumerate(vip):
                    vip_dict[columns[index]] = value
                vip_dict_list.append(vip_dict)

            network_dict['vips'] = vip_dict_list

            networks.append(network_dict)
        return networks

    except Exception as e:
        LOG.error(str(e))
        raise exception.QueryDBException(str(e))


@retry
def ctrlvms_info_get(context, session=None):
    session = session or get_session()
    try:
        hosts_ref = session.query(models.Host.id, models.Host.name,
                                  models.Host.root_user, models.Host.root_pwd,
                                  models.AssignedNetworks.ip).\
            filter(models.Host.node_type.like(["%controller_node%"])).\
            filter(models.Host.id == models.HostInterface.host_id).\
            filter(models.HostInterface.id ==
                   models.AssignedNetworks.interface_id).\
            filter(models.AssignedNetworks.network_id == models.Network.id).\
            filter(models.Host.deleted == undeleted_flag).\
            filter(models.HostInterface.deleted == undeleted_flag).\
            filter(models.AssignedNetworks.deleted == undeleted_flag).\
            filter(models.Network.deleted == undeleted_flag).\
            filter(models.Network.name == "MANAGEMENT").all()
        if not hosts_ref:
            return []

        columns = ["id", "name", "root_user", "root_pwd", "ip"]
        host_details = []
        for host_ref in hosts_ref:
            host_detail = {}
            for index, value in enumerate(host_ref):
                host_detail[columns[index]] = value
            host_details.append(host_detail)

        for host_detail in host_details:
            group_id_ref = session.query(models.GroupHost.group_id).\
                filter(models.GroupHost.host_id == host_detail['id']).\
                filter(models.Host.deleted == undeleted_flag).first()

            if group_id_ref:
                group_id = group_id_ref[0]
            else:
                # No host_detail['group_name'] and host_detail['group_id']
                # for this host_detail
                continue

            group_name_ref = session.query(models.Group.name).\
                filter(models.Group.id == group_id).\
                filter(models.Group.deleted == undeleted_flag).first()

            if group_name_ref:
                group_name = group_name_ref[0]
            else:
                # No host_detail['group_name'] and host_detail['group_id']
                # for this host_detail
                continue

            host_detail['group_name'] = group_name
            host_detail['group_id'] = group_id

        return host_details
    except Exception as e:
        LOG.exception(str(e))
        raise


@retry
def ctrlhosts_info_get(context, session=None):
    session = session or get_session()
    try:
        hosts_ref = session.query(models.Host.id, models.Host.name,
                                  models.AssignedNetworks.ip).\
            filter(models.Host.node_type.like(["%compute_node%"])).\
            filter(models.Host.tecs_daisy_host == 1).\
            filter(models.Host.id == models.HostInterface.host_id).\
            filter(models.HostInterface.id ==
                   models.AssignedNetworks.interface_id).\
            filter(models.AssignedNetworks.network_id == models.Network.id).\
            filter(models.Host.deleted == undeleted_flag).\
            filter(models.HostInterface.deleted == undeleted_flag).\
            filter(models.AssignedNetworks.deleted == undeleted_flag).\
            filter(models.Network.deleted == undeleted_flag).\
            filter(models.Network.name == "MANAGEMENT").all()
        if not hosts_ref:
            return []

        columns = ["id", "name", "ip"]
        host_details = []
        for host_ref in hosts_ref:
            host_detail = {}
            for index, value in enumerate(host_ref):
                host_detail[columns[index]] = value
            host_details.append(host_detail)

        return host_details
    except Exception as e:
        LOG.exception(str(e))
        raise


@retry
def light_host_get(context, host_id, session=None):
    session = session or get_session()
    try:
        host_query_sql = "select id,dmi_uuid,name,resource_type,ipmi_user," \
                         "ipmi_passwd,ipmi_addr,status,root_disk," \
                         "root_lv_size,swap_lv_size,root_user," \
                         "root_pwd,isolcpus," \
                         "hugepagesize,hugepages,\"hugepagesz_2M\",hwm_id,"\
                         "hwm_ip,vcpu_pin_set," \
                         "dvs_high_cpuset,pci_high_cpuset,os_cpus,dvs_cpus," \
                         "config_set_id,dvs_config_type,dvsc_cpus,dvsp_cpus," \
                         "dvsv_cpus,dvsblank_cpus,flow_mode," \
                         "virtio_queue_size,discover_mode,position " \
                         "from hosts where id = '%s' " \
                         "and deleted=%s;" % (host_id, _SQL_UNDELETED_FLAG)
        host_ref = session.execute(host_query_sql).first()
        if not host_ref:
            return {}
        host_detail = dict(host_ref)
        node_type_sql = "select hosts.node_type "\
                        "from hosts "\
                        "where id='%s' and deleted=%s;" % \
                        (host_id, _SQL_UNDELETED_FLAG)
        node_type = session.execute(node_type_sql).first()[0]
        if node_type:
            host_detail['node_type'] = node_type.split(',')
        else:
            host_detail['node_type'] = []

        host_interfaces_sql = \
            "select * from host_interfaces where host_id='%s' " \
            "and is_vf=%s and deleted=%s;" % (
                host_id, _SQL_BOOL_VALUE['0'], _SQL_UNDELETED_FLAG)
        host_interfaces_ref = \
            session.execute(host_interfaces_sql).fetchall()
        host_interfaces = \
            [dict(interface) for interface in host_interfaces_ref]
        host_detail["interfaces"] = host_interfaces

        for interface in host_interfaces:
            assigned_networks_sql = \
                "select assigned_networks.ip,assigned_networks.vswitch_type," \
                "networks.name,networks.network_type as type, " \
                "networks.network_type from  assigned_networks,networks " \
                "where assigned_networks.interface_id='%s' and " \
                "assigned_networks.network_id=networks.id and " \
                "assigned_networks.deleted=%s and networks.deleted=%s;"\
                % (interface["id"], _SQL_UNDELETED_FLAG, _SQL_UNDELETED_FLAG)
            assigned_networks_ref = \
                session.execute(assigned_networks_sql).fetchall()
            assigned_networks = \
                [dict(network._mapping) for network in assigned_networks_ref]
            interface["assigned_networks"] = assigned_networks

        tasks_sql = "select tasks.* from task_host,tasks where " \
                    "task_host.host_id='%s' and task_host.task_id=tasks.id " \
                    "and task_host.deleted=%s and tasks.deleted=%s;" % \
                    (host_id, _SQL_UNDELETED_FLAG, _SQL_UNDELETED_FLAG)
        tasks_ref = session.execute(tasks_sql).fetchall()
        tasks = [dict(task._mapping) for task in tasks_ref]
        host_detail["tasks"] = tasks

        version_sql = "select versions.id as version_id,versions.name " \
                      "as version_name,versions.type, " \
                      "targets.name as target " \
                      "from host_versions,versions,targets where " \
                      "host_versions.host_id='%s' and " \
                      "host_versions.version_id=versions.id and " \
                      "targets.id=versions.target_id and " \
                      "host_versions.deleted=%s and " \
                      "versions.deleted=%s and targets.deleted=%s;" % \
                      (host_id, _SQL_UNDELETED_FLAG,
                       _SQL_UNDELETED_FLAG, _SQL_UNDELETED_FLAG)
        version_ref = session.execute(version_sql).fetchall()
        version_list = [dict(version._mapping) for version in version_ref]
        version_dict = {}
        for version in version_list:
            target = version.get("target")
            version_dict[target] = version
        host_detail["version_list"] = version_dict

        status_sql = "select targets.name,target_status.status," \
                     "target_status.sub_status,target_status.progress," \
                     "target_status.messages from target_status,targets " \
                     "where target_status.host_id='%s' and " \
                     "targets.id=target_status.target_id and " \
                     "target_status.deleted=%s and targets.deleted=%s;" % \
                     (host_id, _SQL_UNDELETED_FLAG, _SQL_UNDELETED_FLAG)
        status_ref = session.execute(status_sql).fetchall()
        status_list = [dict(stat._mapping) for stat in status_ref]
        status_dict = {}
        for status in status_list:
            if status["progress"] is None:
                status["progress"] = 0
            if status["messages"] is None:
                status["messages"] = ""
            target = status.get("name")
            status_dict[target] = status
        host_detail["status_list"] = status_dict

        group_id_sql = "select group_hosts.group_id "\
                       "from group_hosts "\
                       "where group_hosts.host_id='%s' "\
                       "and group_hosts.deleted=%s;" % \
                       (host_id, _SQL_UNDELETED_FLAG)
        group_id_ref = session.execute(group_id_sql).first()
        if group_id_ref:
            group_id = group_id_ref[0]
            host_detail["group_id"] = group_id
        else:
            host_detail["group_id"] = ""
            host_detail["role"] = []
            return host_detail

        group_name_sql = "select groups.name "\
                         "from groups "\
                         "where groups.id='%s' "\
                         "and groups.deleted=%s;" % \
                         (group_id, _SQL_UNDELETED_FLAG)
        group_name = session.execute(group_name_sql).first()[0]
        host_detail['group_name'] = group_name

        role_id_sql = "select group_roles.role_id "\
                      "from group_roles "\
                      "where group_roles.group_id='%s' "\
                      "and group_roles.deleted=%s;" % \
                      (group_id, _SQL_UNDELETED_FLAG)
        role_id_refs = session.execute(role_id_sql).fetchall()
        if not role_id_refs:
            host_detail["role"] = []
            return host_detail
        roles_id = []
        for role_id_ref in role_id_refs:
            roles_id.append(role_id_ref[0])
        host_detail["role_id"] = roles_id

        role_names = []
        for role_id in roles_id:
            role_name_sql = "select roles.name "\
                            "from roles "\
                            "where roles.id='%s' "\
                            "and roles.deleted=%s;" % \
                            (role_id, _SQL_UNDELETED_FLAG)
            role_name = session.execute(role_name_sql).first()[0]
            role_names.append(role_name)
        host_detail['role'] = role_names
        return host_detail
    except Exception as e:
        LOG.exception(str(e))
        raise


@retry
def column_host_get(context, host_id, column, session=None):
    session = session or get_session()
    ADD_PARAMS = ['roles_id', 'roles_name', 'group_id', 'group_name',
                  'interfaces', 'external_static_routes', 'enhanced_config',
                  'resource_zone']
    column_all = column.split(',')
    add_columns = []
    columns = []
    for column in column_all:
        column = column.strip()
        if column in ADD_PARAMS:
            add_columns.append(column)
        else:
            columns.append(column)
    if 'id' not in columns:
        columns.append('id')
    if 'name' not in columns:
        columns.append('name')
    query_columns = []
    for column in columns:
        query_columns.append(getattr(models.Host, column))
    try:
        query = session.query(*query_columns)
        query = query.filter_by(deleted=False).filter_by(id=host_id)
        host_values = query.first()
    except Exception as e:
        LOG.error(str(e))
        raise exception.QueryDBException(str(e))
    host_meta = {}
    if host_values:
        i = 0
        for host_value in host_values:
            host_meta[columns[i]] = host_value
            i += 1
    if not add_columns:
        return host_meta

    for add_column in add_columns:
        if add_column in ['group_id', 'group_name']:
            host_meta[add_column] = ""
        else:
            host_meta[add_column] = []

    group_id = ''
    if 'group_id' or 'group_name' or 'roles_id' or 'roles_name' in add_columns:
        query = session.query(models.GroupHost.group_id).filter_by(deleted=False).\
            filter_by(host_id=host_id)
        if query.first():
            group_id = query.first()[0]
    if group_id and 'group_id' in add_columns:
        host_meta['group_id'] = group_id
    if group_id and 'group_name' in add_columns:
        group_name = session.query(models.Group.name).filter_by(
            deleted=False).filter_by(id=group_id).first()[0]
        host_meta['group_name'] = group_name
    _update_roles_name(add_columns, group_id, host_meta, session)
    _update_host_meta(add_columns, context, host_id, host_meta, session)
    return host_meta


def _update_roles_name(add_columns, group_id, host_meta, session):
    if group_id and ('roles_id' in add_columns
                     or 'roles_name' in add_columns):
        roles_id = []
        query = session.query(models.GroupRole.role_id).filter_by(
            deleted=False).filter_by(group_id=group_id)
        for role_id in query.all():
            roles_id.append(role_id[0])
        if 'roles_id' in add_columns:
            host_meta['roles_id'] = roles_id
        if 'roles_name' in add_columns:
            roles_name = []
            for role_id in roles_id:
                roles_name.append(session.query(models.Role.name).filter_by(
                    deleted=False).filter_by(id=role_id).first()[0])
            host_meta['roles_name'] = roles_name


def _update_host_meta(add_columns, context, host_id, host_meta, session):
    if "interfaces" in add_columns:
        interfaces_list = []
        interfaces = get_host_interface(context, host_id, session=session)
        for interface_obj in interfaces:
            interfaces_list.append(interface_obj.to_dict())
        host_meta['interfaces'] = interfaces_list
    if 'external_static_routes' in add_columns:
        route_dict = external_static_routes_get(context, [host_id])
        host_meta['external_static_routes'] = route_dict.get(host_id) or []
    if 'enhanced_config' in add_columns:
        host_meta['enhanced_config'] = \
            list_compute_enhanced_config(context, host_id)
    if 'resource_zone' in add_columns:
        host_meta['resource_zone'] = \
            host_resource_zone_get(context, host_id=host_id)


@retry
def get_multi_hosts_interfaces_info(context, host_ids=None, session=None):
    session = session or get_session()
    interface_filter = [models.HostInterface.deleted == undeleted_flag,
                        models.HostInterface.is_vf == False]  # noqa
    if host_ids:
        interface_filter.append(models.HostInterface.host_id.in_(host_ids))
    hosts_interface = session.query(models.HostInterface).\
        filter(sa_sql.and_(*interface_filter)).all()
    host_interfaces_dict = {}
    for host_interface in hosts_interface:
        host_id = host_interface.host_id
        interface_detail = host_interface.to_dict()
        del interface_detail['created_at']
        del interface_detail['updated_at']
        del interface_detail['deleted_at']
        if host_id in host_interfaces_dict:
            host_interfaces_dict[host_id].append(interface_detail)
        else:
            host_interfaces_dict[host_id] = [interface_detail]
    return host_interfaces_dict


@retry
def get_multi_hosts_interfaces_v2(
        context, host_ids: list[str] | None = None,
        session: session.Session | None = None) -> dict:
    session = session or get_session()
    host_interfaces_dict = get_multi_hosts_interfaces_info(
        context, host_ids=host_ids, session=session)
    all_interfaces = []
    for ifaces in host_interfaces_dict.values():
        all_interfaces.extend(ifaces)
    all_interfaces_id = [iface['id'] for iface in all_interfaces]
    networks = session.query(models.Network).filter_by(deleted=False).all()
    networks_dict = {network.id: network for network in networks}

    assign_net_filter = [models.AssignedNetworks.deleted == undeleted_flag,
                         models.AssignedNetworks.interface_id.in_(
                             all_interfaces_id)]
    assign_networks = session.query(models.AssignedNetworks). \
        filter(sa_sql.and_(*assign_net_filter)).all()

    network_ids = [assign_network.network_id
                   for assign_network in assign_networks]
    ip_ranges = session.query(models.IpRange).filter(
        models.IpRange.network_id.in_(
            network_ids)).filter_by(deleted=False).all()
    network_ip_ranges_dict: dict[int, list[str]] = {}
    for item in ip_ranges:
        if network_ip_ranges_dict.get(item.network_id):
            if item.cidr not in network_ip_ranges_dict[item.network_id]:
                network_ip_ranges_dict[item.network_id].append(item.cidr)
        else:
            network_ip_ranges_dict[item.network_id] = [item.cidr]

    interface_network_dict: dict[str, list[dict]] = {}
    interface_vswitch_type_dict: dict[str, str] = {}
    for assign_network in assign_networks:
        network_detail = networks_dict[assign_network.network_id]
        assign_network_tmp = \
            {'network_id': network_detail.id,
             'name': network_detail.name,
             'ip': assign_network.ip,
             'type': network_detail.network_type,
             'network_type': network_detail.network_type,
             'is_default_gw': network_detail.is_default_gw,
             'cidr': network_ip_ranges_dict.get(
                 assign_network.network_id, []),
             'vswitch_type': assign_network.vswitch_type or '',
             'dvs_nic_form': assign_network.dvs_nic_form or '',
             'assignnetwork': assign_network.enable_hw_offload or False,
             'is_default_stack': getattr(network_detail, 'is_default_stack', 0)
             }
        if network_detail.network_type == 'MANAGEMENT':
            assign_network_tmp['is_default_stack'] = \
                (1 if utils.get_ip_version(assign_network.ip) ==
                 utils.get_daisy_api_bind_host_ip_version() else 0)
        if interface_network_dict.get(assign_network.interface_id):
            interface_network_dict[
                assign_network.interface_id].append(assign_network_tmp)
        else:
            interface_network_dict[
                assign_network.interface_id] = [assign_network_tmp]
        if not interface_vswitch_type_dict.get(assign_network.interface_id):
            interface_vswitch_type_dict[assign_network.interface_id] = \
                assign_network.vswitch_type or '' \
                if network_detail.network_type in ['DATAPLANE'] else ''

    interface_ips_filter = [models.HostInterfaceIPs.deleted == undeleted_flag,
                            models.HostInterfaceIPs.interface_id.in_(
                                all_interfaces_id)]
    interface_ips = session.query(models.HostInterfaceIPs). \
        filter(sa_sql.and_(*interface_ips_filter)).all()
    interface_ips_dict: dict[str, list[dict]] = {}
    for ip_item in interface_ips:
        ip_item_tmp = {'ip': ip_item.ip,
                       'netmask': ip_item.netmask,
                       'gateway': ip_item.gateway,
                       'is_exist': ip_item.is_exist}
        if interface_ips_dict.get(ip_item.interface_id):
            interface_ips_dict[ip_item.interface_id].append(ip_item_tmp)
        else:
            interface_ips_dict[ip_item.interface_id] = [ip_item_tmp]

    vf_interface_filter = [models.HostInterface.deleted == undeleted_flag,
                           models.HostInterface.is_vf == True]  # noqa
    if host_ids:
        vf_interface_filter.append(models.HostInterface.host_id.in_(host_ids))
    vf_host_interfaces = session.query(models.HostInterface).\
        filter(sa_sql.and_(*vf_interface_filter)).all()
    interface_vf_dict: dict[str, list[dict]] = {}
    for vf_interface in vf_host_interfaces:
        vf_interface_detail = vf_interface.to_dict()
        del vf_interface_detail['created_at']
        del vf_interface_detail['updated_at']
        del vf_interface_detail['deleted_at']
        if interface_vf_dict.get(vf_interface.parent_id):
            interface_vf_dict[
                vf_interface.parent_id].append(vf_interface_detail)
        else:
            interface_vf_dict[vf_interface.parent_id] = [vf_interface_detail]

    for interface_detail in all_interfaces:
        interface_id = interface_detail['id']
        interface_detail['assigned_networks'] = interface_network_dict.get(
            interface_id, [])
        interface_detail['ip_list'] = interface_ips_dict.get(interface_id, [])
        interface_detail['vswitch_type'] = interface_vswitch_type_dict.get(
            interface_id, '')
        if interface_detail.get('is_support_vf'):
            vf_interfaces = interface_vf_dict.get(interface_id, [])
            interface_detail['vf'] = sorted(
                vf_interfaces, key=lambda x: x["vf_index"])
    return host_interfaces_dict


def column_hosts_get_by_ids(context, hosts_id, column='id,name'):
    if not hosts_id:
        return []
    return column_hosts_get(context, column, hosts_id)


@retry
def column_hosts_get(context, column, hosts_id=None,
                     filters=None):
    session = get_session()
    with session.begin():
        ADD_PARAMS = ['roles_id', 'roles_name', 'groups_id',
                      'groups_name', 'cluster', 'interfaces',
                      'status_list', 'version_list', 'tasks',
                      'dispatch_status_list', 'version_history', 'enhanced_config',
                      'batch', 'paas_node', 'task_versions']
        column_all = column.split(',')
        add_columns = []
        columns = []
        for column in column_all:
            column = column.strip()
            if column in ADD_PARAMS:
                add_columns.append(column)
            else:
                columns.append(column)
        if 'id' not in columns:
            columns.append('id')
        if 'name' not in columns:
            columns.append('name')
        hosts_values, task_id = get_hosts_values_in_column_hosts(columns,
                                                                 filters,
                                                                 hosts_id,
                                                                 add_columns,
                                                                 session)
        if not hosts_values:
            return []
        hosts_meta_dict = {}
        for host_values in hosts_values:
            host_meta = {}
            for index, host_value in enumerate(host_values):
                host_meta[columns[index]] = host_value
            hosts_meta_dict[host_meta['id']] = host_meta
        if not add_columns:
            return list(hosts_meta_dict.values())

        update_groups_in_column_hosts(add_columns, hosts_meta_dict, session)
        update_roles_in_column_hosts(add_columns, hosts_meta_dict, session)

        if "interfaces" in add_columns:
            _update_hosts_meta_dict_interfaces(context, hosts_meta_dict, session)

        update_version_history_in_column_hosts(add_columns, context,
                                               hosts_meta_dict, session)
        update_dispatch_status_list_in_column_hosts(add_columns, context,
                                                    hosts_meta_dict, session)
        update_status_list_in_column_hosts(add_columns, context, hosts_meta_dict,
                                           session)
        update_version_list_in_column_hosts(add_columns, context, hosts_meta_dict,
                                            session)
        update_tasks_in_column_hosts(add_columns, session, hosts_meta_dict)
        update_cluster_in_column_hosts(add_columns, session, hosts_meta_dict)
        update_task_hosts_in_column_hosts(add_columns, context, task_id, session,
                                          hosts_meta_dict)
        update_enhanced_in_column_hosts(add_columns, context, hosts_meta_dict)
        update_paas_node_in_column_hosts(add_columns, context, hosts_meta_dict)
        return list(hosts_meta_dict.values())


def get_hosts_values_in_column_hosts(columns, filters, hosts_id,
                                     add_columns, session):
    query_columns = []
    task_id = None
    for column in columns:
        query_columns.append(getattr(models.Host, column))
    filters = copy.deepcopy(filters) if filters else {}
    try:
        target_hosts_id = None
        if 'targets_status' in filters:
            targets_status = filters.pop('targets_status')
            for tgt_sts in targets_status:
                target_hosts_id = get_hosts_id_target_status(
                    [tgt_sts.get('target_name')], [tgt_sts.get('status')],
                    hosts_id=target_hosts_id)
        query = session.query(*query_columns)
        query = query.filter_by(deleted=False)
        if hosts_id:
            query = query.filter(models.Host.id.in_(hosts_id))
        if target_hosts_id:
            query = query.filter(models.Host.id.in_(target_hosts_id))
        if 'status' in filters:
            status = filters.pop('status')
            query = query.filter_by(status=status)
        if 'name' in filters:
            name = filters.pop('name')
            query = query.filter_by(name=name)
        if 'mark_replace' in filters:
            mark_replace = filters.pop('mark_replace')
            query = query.filter_by(mark_replace=mark_replace)
        if 'tecs_daisy_host' in filters:
            tecs_daisy_host = filters.pop('tecs_daisy_host')
            query = query.filter_by(tecs_daisy_host=tecs_daisy_host)
        if "dmi_uuid" in filters:
            query = query.filter_by(dmi_uuid=filters.pop("dmi_uuid"))
        task_id = ""
        if 'task_id' in filters:
            add_columns.append('task_id')
            task_id = filters.pop('task_id')
            query = query.filter(models.Host.tasks.any(id=task_id))
        if 'node_type' in filters:
            nodetypes = filters.pop('node_type').split(',')
            node_type_rule = []
            for nodetype in nodetypes:
                nodetype = '%' + nodetype + '%'
                node_type_rule.append(models.Host.node_type.like([nodetype]))
            query = query.filter(sqlalchemy.or_(*node_type_rule))
        vm_filter = models.Host.node_type.like(["%controller_node%"])
        vm_host_filter = [models.Host.node_type.like(["%compute_node%"]),
                          models.Host.tecs_daisy_host == 1]
        if filters.get('nodefilter') == ['ctrlvms']:
            query = query.filter(vm_filter)
        if filters.get('nodefilter') == ['ctrlhosts']:
            query = query.filter(sqlalchemy.and_(*vm_host_filter))
        if filters.get('nodefilter') == ['ctrlvms', 'ctrlhosts']:
            query = query.filter(sqlalchemy.or_(
                vm_filter, sqlalchemy.and_(*vm_host_filter)))
        if 'part_host_name' in filters:
            part_host_name = filters.pop('part_host_name')
            query = query.filter(
                models.Host.name.like('%' + part_host_name + '%'))
        query = get_hosts_values_by_cluster_id_filters(filters, query)
        query = get_hosts_values_by_batch_filters(filters, query, task_id)
        hosts_values = query.all()
    except Exception as e:
        LOG.exception(str(e))
        raise
    return hosts_values, task_id


def get_hosts_values_by_cluster_id_filters(filters, query):
    if 'cluster_id' in filters:
        cluster_id = filters.pop('cluster_id')
        query = query.filter(models.ClusterHost.cluster_id == cluster_id)
        query = query.filter(models.ClusterHost.host_id == models.Host.id)
        query = query.filter(models.ClusterHost.deleted == undeleted_flag)
    return query


def get_hosts_values_by_batch_filters(filters, query, task_id):
    if 'batch' in filters:
        batch = filters.pop('batch')
        query = query.filter(models.TaskHost.batch == batch)
        query = query.filter(models.TaskHost.host_id == models.Host.id)
        query = query.filter(models.TaskHost.deleted == undeleted_flag)
        if task_id:
            query = query.filter(models.TaskHost.task_id == task_id)
    return query


def update_groups_in_column_hosts(add_columns, hosts_meta_dict, session):
    if 'groups_id' in add_columns or 'groups_name' in add_columns:
        # ECNO: 614008493563 reason: default [] needed
        for host_meta in hosts_meta_dict.values():
            host_meta['groups_id'] = []
            host_meta['groups_name'] = []
        group_filter = [models.GroupHost.deleted == undeleted_flag,
                        models.Group.deleted == undeleted_flag,
                        models.GroupHost.group_id == models.Group.id,
                        models.GroupHost.host_id.in_(hosts_meta_dict.keys())]

        group_query = session.query(models.GroupHost.host_id,
                                    models.GroupHost.group_id,
                                    models.Group.name).filter(
            sa_sql.and_(*group_filter))
        hosts_group = group_query.all()
        for host_group in hosts_group:
            host_meta = hosts_meta_dict[host_group.host_id]
            if host_group.group_id not in host_meta['groups_id']:
                host_meta['groups_id'].append(host_group.group_id)
            if host_group.name not in host_meta['groups_name']:
                host_meta['groups_name'].append(host_group.name)


def update_roles_in_column_hosts(add_columns, hosts_meta_dict, session):
    if 'roles_id' in add_columns or 'roles_name' in add_columns:
        for host_meta in hosts_meta_dict.values():
            host_meta['roles_id'] = []
            host_meta['roles_name'] = []
        role_filter = [models.GroupHost.deleted == undeleted_flag,
                       models.GroupRole.deleted == undeleted_flag,
                       models.Role.deleted == undeleted_flag,
                       models.GroupHost.group_id == models.GroupRole.group_id,
                       models.GroupRole.role_id == models.Role.id,
                       models.GroupHost.host_id.in_(hosts_meta_dict.keys())]

        role_query = session.query(models.GroupHost.host_id,
                                   models.GroupRole.role_id,
                                   models.Role.name).filter(
            sa_sql.and_(*role_filter))
        host_roles = role_query.all()
        for host_role in host_roles:
            host_meta = hosts_meta_dict[host_role.host_id]
            if host_role.role_id not in host_meta['roles_id']:
                host_meta['roles_id'].append(host_role.role_id)
            if host_role.name not in host_meta['roles_name']:
                host_meta['roles_name'].append(host_role.name)


def update_version_history_in_column_hosts(add_columns, context,
                                           hosts_meta_dict, session):
    if "version_history" not in add_columns:
        return
    version_history_list = get_multi_hosts_version_history_list(
        context, hosts_meta_dict.keys(), session)
    version_history_hash = {}
    for version_history in version_history_list:
        host_id = version_history['host_id']
        host_version = {
            "version_id": version_history["version_id"],
            "version_type": version_history["version_type"],
            "version_name": version_history["version_name"],
            "updated_at": version_history["updated_at"],
            "target_version_id": version_history["target_version_id"],
            "has_rollback": version_history['has_rollback']
        }
        if host_id in version_history_hash:
            version_history_hash[host_id].append(host_version)
        else:
            version_history_hash[host_id] = [host_version]
    for host_id, host_meta in hosts_meta_dict.items():
        host_vers = version_history_hash.get(host_id, [])
        sorted_versions = get_sorted_version_history_list_by_type(host_vers)
        host_meta['version_history'] = sorted_versions


def update_dispatch_status_list_in_column_hosts(add_columns, context,
                                                hosts_meta_dict, session):
    if "dispatch_status_list" not in add_columns:
        return
    dispatch_status_list = get_multi_hosts_dispatch_status_list(
        context, hosts_meta_dict.keys(), session)
    dispatch_status_hash = {}
    for dispatch_status in dispatch_status_list:
        host_id = dispatch_status['host_id']
        status = {
            "version_id": dispatch_status["version_id"],
            "version_name": dispatch_status["version_name"],
            "status": dispatch_status["status"],
            "progress": dispatch_status["progress"],
            "messages": dispatch_status["messages"],
            "created_at": dispatch_status["created_at"],
            "updated_at": dispatch_status["updated_at"],
            "add_info": dispatch_status["add_info"]
        }
        if host_id in dispatch_status_hash:
            dispatch_status_hash[host_id].append(status)
        else:
            dispatch_status_hash[host_id] = [status]
    for host_id, host_meta in hosts_meta_dict.items():
        host_meta["dispatch_status_list"] = \
            dispatch_status_hash.get(host_id, [])


def update_status_list_in_column_hosts(add_columns, context, hosts_meta_dict,
                                       session):
    if "status_list" in add_columns:
        hosts_status = get_multi_hosts_status_list(
            context, hosts_meta_dict.keys(), session)
        host_status_hash = {}
        for status in hosts_status:
            host_id = status['host_id']
            host_status = {status.get("target"): status}
            if host_id in host_status_hash:
                host_status_hash[host_id].update(host_status)
            else:
                host_status_hash[host_id] = host_status
        for host_id, host_meta in hosts_meta_dict.items():
            host_meta["status_list"] = host_status_hash.get(host_id, {})


def update_version_list_in_column_hosts(add_columns, context, hosts_meta_dict,
                                        session):
    if 'version_list' in add_columns:
        hosts_version = get_multi_hosts_version_list(
            context, hosts_meta_dict.keys(), session)
        for host_id in hosts_meta_dict.keys():
            hosts_meta_dict[host_id]['version_list'] = {}
        host_version_hash = {}
        for version in hosts_version:
            host_id = version["host_id"]
            if version.get("target") == "thirdpkg" and \
                    version.get("type") and \
                    version.get("type") != "thirdpkg":
                target = "thirdpkg" + "_" + version["type"]
                host_version = {
                    target: {
                        "version_id": version["version_id"],
                        "version_name": version["version_name"],
                        "type": version["type"],
                        "version": version["version"],
                        "patchs": version.get('patchs', [])
                    }
                }
            else:
                host_version = {version.get("target"): {
                    "version_id": version["version_id"],
                    "version_name": version["version_name"],
                    "type": version["type"],
                    "version": version["version"],
                    "patchs": version.get('patchs', [])}}
            if host_id in host_version_hash:
                host_version_hash[host_id].update(host_version)
            else:
                host_version_hash[host_id] = host_version
        for host_id, versions in host_version_hash.items():
            hosts_meta_dict[host_id]['version_list'] = versions or {}


def update_tasks_in_column_hosts(add_columns, session, hosts_meta_dict):
    if 'tasks' in add_columns:
        task_columns = ['id', 'name', 'targets', 'type', 'cur_step',
                        'expires_at', 'cluster_id', 'status']
        task_filter = [models.Task.deleted == undeleted_flag,
                       models.TaskHost.deleted == undeleted_flag,
                       models.TaskHost.task_id == models.Task.id,
                       models.TaskHost.host_id.in_(hosts_meta_dict.keys())]
        query_columns = [models.TaskHost.host_id]
        for task_column in task_columns:
            query_columns.append(getattr(models.Task, task_column))
        hosts_tasks = session.query(*query_columns).filter(
            sa_sql.and_(*task_filter)).all()

        task_infos = session.query(models.TaskInfo).filter_by(
            deleted=undeleted_flag).all()
        task_info_dict = {item.task_id: item.to_dict() for item in task_infos}
        for host_task in hosts_tasks:
            task_meta = host_task._asdict()
            task_meta['task_info'] = task_info_dict.get(task_meta['id'], {})
            host_id = task_meta.pop('host_id', None)
            if hosts_meta_dict[host_id].get('tasks'):
                hosts_meta_dict[host_id].get('tasks').append(task_meta)
            else:
                hosts_meta_dict[host_id]['tasks'] = [task_meta]


def update_cluster_in_column_hosts(add_columns, session, hosts_meta_dict):
    if 'cluster' in add_columns:
        cluster_columns = ['id', 'name', 'type']
        query_columns = [models.ClusterHost.host_id]
        for column in cluster_columns:
            query_columns.append(getattr(models.Cluster, column))
        cluster_filter = [
            models.Cluster.deleted == undeleted_flag,
            models.ClusterHost.deleted == undeleted_flag,
            models.ClusterHost.cluster_id == models.Cluster.id,
            models.ClusterHost.host_id.in_(hosts_meta_dict.keys())]
        cluster_query = session.query(*query_columns)
        hosts_clusters = cluster_query.filter(
            sa_sql.and_(*cluster_filter)).all()
        for host_cluster in hosts_clusters:
            cluster_meta = {}
            host_id = host_cluster[0]
            for index, task_value in enumerate(host_cluster[1:]):
                cluster_meta[cluster_columns[index]] = task_value
            if hosts_meta_dict[host_id].get('cluster'):
                hosts_meta_dict[host_id].get('cluster').append(cluster_meta)
            else:
                hosts_meta_dict[host_id]['cluster'] = [cluster_meta]


def update_task_hosts_in_column_hosts(add_columns, context, task_id,
                                      session, hosts_meta_dict):
    if 'task_id' not in add_columns:
        return

    if set(add_columns) & {'batch', 'task_versions'}:
        task_hosts = get_task_hosts(context, task_id, session)
        for task_host in task_hosts:
            task_host = task_host.to_dict()
            if task_host['host_id'] in hosts_meta_dict:
                hosts_meta_dict[task_host['host_id']]['batch'] = \
                    task_host.get('batch') or ''
                hosts_meta_dict[task_host['host_id']]['task_versions'] = \
                    task_host.get('versions', {})


def update_enhanced_in_column_hosts(add_columns, context, hosts_meta_dict):
    if 'enhanced_config' in add_columns:
        for host_id, enhanced_config in \
                list_computes_enhanced_config_all(
                    context, hosts_meta_dict).items():
            hosts_meta_dict[host_id]['enhanced_config'] = enhanced_config


def update_paas_node_in_column_hosts(add_columns, context, hosts_meta_dict):
    if 'paas_node' in add_columns:
        paas_nodes = paas_node_get(context, {})
        for paas_node in paas_nodes:
            if paas_node.get('host_id') in hosts_meta_dict:
                hosts_meta_dict[paas_node.get('host_id')]['paas_node_meta'] \
                    = paas_node.to_dict()


def _update_hosts_meta_dict_interfaces(context, hosts_meta_dict, session):
    host_interfaces = get_multi_hosts_interfaces_v2(
        context, hosts_meta_dict.keys(), session=session)
    for host_id, host_meta in hosts_meta_dict.items():
        host_meta['interfaces'] = host_interfaces.get(host_id, [])


@retry
def get_cluster_detail(cluster_id):
    session = get_session()
    cluster_detail = {}
    try:
        # query cluster
        cluster_sql = "select * from clusters where id='%s' and deleted=%s;" % \
                      (cluster_id, _SQL_UNDELETED_FLAG)
        cluster_ref = session.execute(cluster_sql).first()
        if not cluster_ref:
            return cluster_detail
        cluster_detail = dict(cluster_ref._mapping)

        # query hosts
        hosts_sql = "select hosts.* from hosts,cluster_hosts where " \
                    "cluster_hosts.cluster_id='%s' and " \
                    "cluster_hosts.host_id=hosts.id and " \
                    "cluster_hosts.deleted=%s and hosts.deleted=%s;" % \
                    (cluster_id, _SQL_UNDELETED_FLAG, _SQL_UNDELETED_FLAG)
        hosts_ref = session.execute(hosts_sql).fetchall()
        host_detail = [dict(host._mapping) for host in hosts_ref]
        cluster_detail["hosts"] = host_detail
        for host in host_detail:
            # query host interface except vf info
            interface_sql = "select * from host_interfaces where " \
                            "host_id='%s' and is_vf=%s and deleted=%s;" \
                            % (host.get("id"), _SQL_BOOL_VALUE['0'],
                               _SQL_UNDELETED_FLAG)
            interface_ref = session.execute(interface_sql).fetchall()
            interface_detail = [dict(interface._mapping)
                                for interface in interface_ref]
            host["interfaces"] = interface_detail
            for interface in interface_detail:
                # query assigned networks
                assign_network_sql = "select * from assigned_networks where "\
                                     "interface_id='%s' and deleted=%s;"\
                                     % (interface.get("id"),
                                        _SQL_UNDELETED_FLAG)
                assign_network_ref = \
                    session.execute(assign_network_sql).fetchall()
                assigned_networks = [
                    dict(net._mapping) for net in assign_network_ref]
                interface["assigned_networks"] = assigned_networks

            # query host roles
            host_roles_sql = "select * from host_roles where host_id='%s' " \
                             "and deleted=%s;" % \
                             (host.get("id"), _SQL_UNDELETED_FLAG)
            host_roles_ref = session.execute(host_roles_sql).fetchall()
            host_roles = [dict(role._mapping) for role in host_roles_ref]
            host["roles"] = host_roles

        # query cluster networks
        networks_sql = "select * from networks,cluster_networks where " \
                       "cluster_networks.cluster_id='%s' "\
                       "and cluster_networks.network_id = networks.id " \
                       "and cluster_networks.deleted=%s " \
                       "and networks.deleted=%s;" % (cluster_id,
                                                     _SQL_UNDELETED_FLAG,
                                                     _SQL_UNDELETED_FLAG)
        networks_ref = session.execute(networks_sql).fetchall()
        networks = [dict(net._mapping) for net in networks_ref]
        # keep previous dict fields
        for net in networks:
            network_id = net['network_id']
            net['id'] = network_id
            del net['network_id']
        cluster_detail["networks"] = networks
        # LOG.info("cluster: %s networks: %s" % (cluster_id, cluster
        # detail['networks']))

        # query cluster roles
        roles_sql = "select * from roles where cluster_id='%s' " \
                    "and deleted=%s;" % (cluster_id, _SQL_UNDELETED_FLAG)
        roles_ref = session.execute(roles_sql).fetchall()
        roles = [dict(role._mapping) for role in roles_ref]
        cluster_detail["roles"] = roles
        for role in roles:
            services_sql = "select services.* from services,service_roles " \
                           "where service_roles.role_id='%s' and " \
                           "service_roles.service_id=services.id and " \
                           "services.deleted=%s and service_roles.deleted=%s" \
                           " and services.component_id not in " \
                           "(select component_id from component_config " \
                           "where cluster_id='%s' and enable=0 " \
                           "and deleted=%s);" % \
                           (role.get("id"),
                            _SQL_UNDELETED_FLAG,
                            _SQL_UNDELETED_FLAG,
                            cluster_id,
                            _SQL_UNDELETED_FLAG)
            services_ref = session.execute(services_sql).fetchall()
            services = [dict(service._mapping) for service in services_ref]
            role["services"] = services

            disk_sql = "select * from service_disks " \
                       "where role_id='%s' and deleted=%s;" % \
                       (role.get("id"), _SQL_UNDELETED_FLAG)
            disk_ref = session.execute(disk_sql).fetchall()
            disks = [dict(disk._mapping) for disk in disk_ref]
            role["disks"] = disks

        # query cluster components
        components_sql = "select * from components where id not in " \
                         "(select component_id from component_config " \
                         "where cluster_id='%s' and " \
                         "enable=0 and deleted=%s) " \
                         "and deleted=%s;" % \
                         (cluster_id,
                          _SQL_UNDELETED_FLAG, _SQL_UNDELETED_FLAG)
        components_ref = session.execute(components_sql).fetchall()
        components = [dict(component._mapping) for component in components_ref]
        cluster_detail["components"] = components

        # query cluster optional_components
        opt_components_sql = "select * from components where id in " \
                             "(select component_id from component_config " \
                             "where cluster_id='%s' and enable=1 and " \
                             "deleted=%s) and deleted=%s;" % \
                             (cluster_id,
                              _SQL_UNDELETED_FLAG, _SQL_UNDELETED_FLAG)
        opt_components_ref = session.execute(opt_components_sql).fetchall()
        optional_components = [dict(opt_component._mapping)
                               for opt_component in opt_components_ref]

        cluster_detail["optional_components"] = optional_components
        return cluster_detail
    except Exception as e:
        LOG.exception(str(e))
        raise


@retry
def update_cluster_float_ip(cluster_id, public_ip, ha_ip):
    """Update float ip."""
    session = get_session()
    with session.begin():
        cluster_ref = session.query(models.Cluster).filter_by(id=cluster_id).\
            filter_by(deleted=False).first()
        if cluster_ref:
            cluster_ref.update({"public_vip": public_ip})
            cluster_ref.save(session=session)
        role_ref = session.query(models.Role).\
            filter_by(cluster_id=cluster_id).\
            filter_by(name="reverse_proxy").\
            filter_by(deleted=False).first()
        if role_ref:
            values = {"public_vip": public_ip, "vip": ha_ip,
                      "db_vip": ha_ip, "glance_vip": ha_ip}
            role_ref.update(values)
            role_ref.save(session=session)


@retry
def _host_config_get(context, filters, session=None):
    """Get a host configuration or raise if it does not exist."""
    session = session or get_session()

    query = session.query(models.HostsConfig).filter_by(deleted=False)
    if filters.get('host_id'):
        query = query.filter_by(host_id=filters['host_id'])
    host_config = query.all()
    if filters.get('host_id'):
        if len(host_config) > 1:
            msg = "%s host configurations were found with id: %s" % \
                  (len(host_config), filters['host_id'])
            LOG.error(msg)
            raise exception.Invalid(msg)
    return host_config


@retry
@utils.no_4byte_params
def _host_config_update(context, values, host_id):
    """
    Used internally by logical_volume_add and logical_volume_update

    update a record by host_id, not host_config_id
    :param context: Request context
    :param values: A dict of attributes to set
    :param host_id: If None, create the host_config,
    otherwise, find and update it
    """
    update_hwinfo_change(context)
    values = values.copy()
    session = get_session()
    with session.begin():
        host_id = host_id or values['host_id']
        query = session.query(models.HostsConfig).filter_by(
            host_id=host_id).filter_by(deleted=False)
        if len(query.all()):
            _drop_protected_attrs(models.HostsConfig, values)
            values['updated_at'] = timeutils.utcnow()
            updated = query.update(values, synchronize_session='fetch')
            if not updated:
                msg = 'update host %s config failed' % host_id
                raise exception.Conflict(msg)
        else:
            host_config = models.HostsConfig()
            host_config.update(values)
            _update_values(host_config, values)
            try:
                host_config.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate(
                    "host id %s already exists!" % values['host_id'])

            host_id = host_config.host_id
    host_config = _host_config_get(context, {'host_id': host_id}, session)
    return host_config[0].to_dict()


@retry
def host_config_update(context, host_id, values):
    """
    update a host configuration from the values dictionary.
    :raises NotFound if host config does not exist.
    """
    return _host_config_update(context, values, host_id)


@retry
def host_config_add(context, values):
    """
    add a host configuration from the values dictionary.
    :raises NotFound if host config does not exist.
    """
    return _host_config_update(context, values, None)


@retry
def host_config_get(context, host_id):
    host_config = _host_config_get(context, {'host_id': host_id})
    if len(host_config) == 0:
        msg = "No host_config found for host %s" % host_id
        LOG.error(msg)
        raise exception.NotFound(msg)
    return host_config[0].to_dict()


def _host_config_delete(context, session, filters):
    """Destroy the host config or raise if it does not exist."""
    host_config_refs = _host_config_get(context, filters, session)
    for ref in host_config_refs:
        ref.delete(session=session)


@retry
def host_config_delete(context, filters):
    """Destroy the host config or raise if it does not exist."""
    session = get_session()
    with session.begin():
        _host_config_delete(context, session, filters)


@retry
def host_config_list(context, filters):
    session = get_session()
    with session.begin():
        query = session.query(models.HostsConfig).filter_by(deleted=False)
        if filters.get('host_id'):
            query = query.filter_by(host_id=filters['host_id'])
        elif filters.get('hosts_id'):
            query = query.filter(models.HostsConfig.host_id.in_(
                                 filters["hosts_id"]))
        hosts_config_ref = query.all()
        hosts_config = [ref.to_dict() for ref in hosts_config_ref]
        tmp_hosts_config = copy.deepcopy(hosts_config)
        if filters.get('cluster_id'):
            cluster_id = filters['cluster_id']
            cluster_hosts_id = get_cluster_host(context, cluster_id, session)
            for host_config in tmp_hosts_config:
                if host_config['host_id'] not in cluster_hosts_id:
                    hosts_config.remove(host_config)
        if filters.get('task_id'):
            task_id = filters['task_id']
            task_hosts_ref = _task_host_get(context, task_id, session)
            task_hosts_id = [ref.host_id for ref in task_hosts_ref]
            for host_config in tmp_hosts_config:
                if host_config['host_id'] not in task_hosts_id:
                    hosts_config.remove(host_config)
    return hosts_config


@retry
def get_targets_data_by_name(context, target_name):
    session = get_session()
    targets_data = _get_targets_data_by_name(context, target_name, session)
    targets_data_dict = {}
    for data in targets_data:
        targets_data_dict['id'] = data.id
        targets_data_dict['target_name'] = data.target_name
        targets_data_dict['target_data'] = data.target_data
    return targets_data_dict


@retry
def _get_targets_data_by_name(context, target_name, session=None):
    session = session or get_session()
    query = session.query(models.TargetsData).filter_by(
        target_name=target_name).filter_by(deleted=False)
    targets_data = query.all()
    return targets_data


@retry
def update_target_data(context, target_name, target_data):
    session = get_session()
    values = {'target_name': target_name, 'target_data': target_data}
    with session.begin():
        origin_targets_data = _get_targets_data_by_name(
            context, target_name, session)
        if not origin_targets_data:
            targets_data = models.TargetsData()
            targets_data.update(values)
            _update_values(targets_data, values)
            targets_data.save(session=session)
        else:
            target_data_ref = origin_targets_data[0]
            target_data_ref.update(values)
            target_data_ref.save(session=session)
    return get_targets_data_by_name(context, target_name)


@retry
def delete_target_data(context, target_name, session=None):
    session = session or get_session()
    with session.begin():
        origin_targets_data = _get_targets_data_by_name(
            context, target_name, session)
        for ref in origin_targets_data:
            ref.delete(session=session)


@retry
def get_ha_hosts_target_status(cluster_id, target_name):
    session = get_session()
    controller_hosts = session.query(models.Host).filter_by(deleted=False).\
        filter(models.Host.node_type.like(["%controller_node%"])).\
        filter(models.Host.id == models.ClusterHost.host_id).\
        filter(models.ClusterHost.cluster_id == cluster_id).all()
    target_status = []
    tecs_config_id = session.query(models.Targets).filter_by(deleted=False).\
        filter_by(name=target_name).first().id
    for controller_host in controller_hosts:
        host_status = session.query(models.TargetStatus).filter_by(deleted=False).\
            filter(models.TargetStatus.host_id == controller_host.id).\
            filter(models.TargetStatus.target_id == tecs_config_id).first()
        if not target_status:
            continue
        target_status.append(host_status.status)
    return target_status


def _check_interface_id(interface_id):
    if (interface_id and
            len(interface_id) > models.HostInterface.id.property.columns[0].type.length):
        raise exception.NotFound()


@retry
def interface_get(context, interface_id, force_show_deleted=False):
    """Get an host or raise if it does not exist."""
    _check_interface_id(interface_id)
    session = get_session()

    try:
        query = session.query(models.HostInterface).filter_by(id=interface_id)

        # filter out deleted items if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)

        interface = query.one()
    except sa_orm.exc.NoResultFound:
        msg = "No host found with ID %s" % interface_id
        LOG.error(msg)
        raise exception.NotFound(msg)

    return interface


@retry
def host_item_update(context, values, host_id):
    """
    Used internally by logical_volume_add and logical_volume_update

    update a record by host_id, not host_config_id
    :param context: Request context
    :param values: A dict of attributes to set
    :param host_id: If None, create the host_config,
    otherwise, find and update it
    """
    update_hwinfo_change(context)
    values = values.copy()
    session = get_session()
    with session.begin():
        if host_id:
            _filter_out_enhanced_params(values)
            values['updated_at'] = timeutils.utcnow()
            host_ref = session.query(models.Host).filter_by(
                id=host_id).filter_by(deleted=False).first()
            if host_ref:
                host_ref.update(values)
                host_ref.save(session=session)


# only for TECS, because network_type is replaced to network_name
@retry
def get_host_net_info(host_id, network_type):
    """
    host_id : host id
    network_type: network type,MANAGEMENT,STORAGE_MNT,PUBLICAPI...

    return {id:host_id,name:host_name,root_user:user,root_pwd:pwd,
           interface:host_interface,ip:network_ip,network_type:network_type}
    """
    session = get_session()
    host_net_sql =\
        "select hosts.id,hosts.name, hosts.root_user," \
        "hosts.root_pwd, hosts.tecs_daisy_host, hosts.node_type," \
        "host_interfaces.name as interface, assigned_networks.ip, " \
        "networks.network_type from hosts,host_interfaces," \
        "assigned_networks,networks where hosts.id='%s' and hosts.deleted=%s" \
        " and hosts.id=host_interfaces.host_id and host_interfaces.deleted=%s" \
        " and assigned_networks.interface_id= host_interfaces.id and " \
        "assigned_networks.deleted=%s and " \
        "networks.id=assigned_networks.network_id and networks.deleted=%s " \
        "and networks.network_type='%s';" % \
        (host_id, _SQL_UNDELETED_FLAG, _SQL_UNDELETED_FLAG,
         _SQL_UNDELETED_FLAG, _SQL_UNDELETED_FLAG, network_type)
    if network_type == 'MANAGEMENT':
        host_net_sql = utils.right_replace(
            host_net_sql, 'network_type', 'name')
    host_net_ref = session.execute(host_net_sql).first()
    if host_net_ref:
        host_net_ref = dict(host_net_ref._mapping)
    return host_net_ref


@retry
def host_interface_item_update(interface_id, values):
    """
    Used internally by update support_max_vf,or other values

    update a record by interface_id
    :param values: A dict of attributes to set
    :param interface_id: Interface ID,not None
    """
    context = None
    update_hwinfo_change(context)
    values = values.copy()
    session = get_session()
    with session.begin():
        if interface_id:
            values['updated_at'] = timeutils.utcnow()
            host_interface_ref = session.query(models.HostInterface).filter_by(
                id=interface_id).filter_by(deleted=False).first()
            if host_interface_ref:
                host_interface_ref.update(values)
                host_interface_ref.save(session=session)


def _get_host_id_by_asgn_ip(session, ip):
    host_id = None
    interface_id = None
    assigned_net_ref = session.query(models.AssignedNetworks).filter_by(
        ip=ip).filter_by(deleted=False).first()
    if assigned_net_ref:
        interface_id = assigned_net_ref.interface_id
    else:
        return host_id
    host_interface_ref = None
    if interface_id:
        host_interface_ref = session.query(models.HostInterface).filter_by(
            id=interface_id).filter_by(deleted=False).one()
    if host_interface_ref:
        host_id = host_interface_ref.host_id
    return host_id


@retry
def get_host_id_by_ip(context: Any, ip: str,
                      session: Session | None = None) -> str:
    session = session or get_session()
    host_ids = get_host_ids_by_ip(context, ip, session)
    return host_ids[0] if host_ids else ''


def _get_interface_ids_by_ip(session: Session, ip: str) -> list[str]:
    assigned_net_refs = session.query(
        models.AssignedNetworks.interface_id).filter_by(
        ip=ip).filter_by(deleted=False).all()
    interface_ids = [ref.interface_id for ref in assigned_net_refs
                     if ref.interface_id]
    if interface_ids:
        return interface_ids
    interfaces_ip_refs = session.query(
        models.HostInterfaceIPs.interface_id).filter_by(
        ip=ip).filter_by(deleted=False).filter_by(is_exist=True).all()
    return [ref.interface_id for ref in interfaces_ip_refs
            if ref.interface_id]


@retry
def get_host_ids_by_ip(context: Any, ip: str,
                       session: Session | None = None) -> list:
    session = session or get_session()
    interface_ids = _get_interface_ids_by_ip(session, ip)
    if not interface_ids:
        return []
    host_interface_refs = session.query(
        models.HostInterface.host_id).filter(
        models.HostInterface.id.in_(interface_ids)).filter_by(
        deleted=False).all()
    return list(dict.fromkeys(ref.host_id for ref in host_interface_refs))


@retry
def get_host_id_by_name(context, name):
    """
    return host_id by name
    :param ip: host name
    name -> host_id
    return host_id
    """
    host_id = ''
    session = get_session()
    host_info_ref = session.query(models.Host).filter_by(
        name=name).filter_by(deleted=False).first()
    if host_info_ref:
        host_id = host_info_ref.id
    return host_id


@retry
def get_host_info_by_ip(context, ip):
    """
    Used internally by update support_max_vf,or other values
    return host_id by ip
    :param ip: host ip
    ip -> host_interfaces_ip/assigned_networks -> inteface_id
    inteface_id -> host_interfaces -> host_id -> user/pwd
    return base host info
    """
    host_info = dict()
    session = get_session()
    with session.begin():
        interface_id = ""
        assigned_net_ref = session.query(models.AssignedNetworks).filter_by(
            ip=ip).filter_by(deleted=False).first()
        interfaces_ip_ref = session.query(models.HostInterfaceIPs).filter_by(
            ip=ip).filter_by(deleted=False).filter_by(is_exist=True).first()
        if assigned_net_ref:
            interface_id = assigned_net_ref.interface_id
        elif interfaces_ip_ref:
            interface_id = interfaces_ip_ref.interface_id
        if not interface_id:
            return {}
        host_interface_ref = session.query(models.HostInterface).filter_by(
            id=interface_id).filter_by(deleted=False).one()
        if host_interface_ref:
            host_id = host_interface_ref.host_id
            host_info = host_get(context, host_id, session).to_dict()
    return host_info


@retry
def get_hosts_id_by_network_ids(network_ids):
    hosts_ref = []
    session = get_session()
    with session.begin():
        # interface_id= ""
        hosts_ref = session.query(models.Host.id).filter(
            models.AssignedNetworks.deleted == False).filter(
            models.AssignedNetworks.network_id.in_(network_ids)).\
            filter(models.AssignedNetworks.interface_id == models.HostInterface.id).\
            filter(models.HostInterface.host_id == models.Host.id).all()
    hosts_id = [host.id for host in hosts_ref]
    return hosts_id


def _check_group_id(group_id):
    """
    check if the given group id is valid before executing operations. For
    now, we only check its length. The original purpose of this method is
    wrapping the different behaviors between
    MySql and DB2 when the group id
    length is longer than the defined length in database model.
    :param group_id: The id of the group we want to check
    :return: Raise NoFound exception if given group id is invalid
    """
    if (group_id and
        len(group_id) >
            models.Group.id.property.columns[0].type.length):
        raise exception.NotFound()


@retry
def _group_get(context, group_id, session=None,
               force_show_deleted=False):
    """Get an group or raise if it does not exist."""
    session = session or get_session()

    try:
        query = session.query(models.Group).filter_by(
            id=group_id).filter_by(deleted=False)
        # filter out deleted items if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)

        group = query.one()

    except sa_orm.exc.NoResultFound:
        msg = "No group found with ID %s" % group_id
        LOG.error(msg)
        raise exception.NotFound(msg)

    return group


def group_get(context, group_id, session=None,
              force_show_deleted=False):
    _check_group_id(group_id)
    group = _group_get(context, group_id, session=session,
                       force_show_deleted=force_show_deleted)
    return group


@retry
def group_get_all(context, filters=None, marker=None, limit=None,
                  sort_key=None, sort_dir=None):
    sort_key = ['created_at'] if not sort_key else sort_key

    default_sort_dir = 'desc'

    if not sort_dir:
        sort_dir = [default_sort_dir] * len(sort_key)
    elif len(sort_dir) == 1:
        default_sort_dir = sort_dir[0]
        sort_dir *= len(sort_key)

    filters = copy.deepcopy(filters) if filters else {}

    showing_deleted = 'changes-since' in filters or filters.get('deleted',
                                                                False)
    marker_group = None
    if marker is not None:
        marker_group = _group_get(context,
                                  marker,
                                  force_show_deleted=showing_deleted)

    for key in ['created_at', 'id']:
        if key not in sort_key:
            sort_key.append(key)
            sort_dir.append(default_sort_dir)

    session = get_session()
    query = session.query(models.Group).filter_by(deleted=showing_deleted)
    if 'name' in filters:
        query = query.filter_by(name=filters.pop('name'))
    if 'type' in filters:
        query = query.filter_by(type=filters.pop('type'))
    if 'group_type' in filters:
        query = query.filter_by(group_type=filters.pop('group_type'))
    if 'cluster_id' in filters:
        query = query.filter_by(cluster_id=filters.pop('cluster_id'))
    query = _paginate_query(query, models.Group, limit,
                            sort_key,
                            marker=marker_group,
                            sort_dir=None,
                            sort_dirs=sort_dir)

    groups = []
    for group in query.all():
        group_dict = group.to_dict()
        groups.append(group_dict)
    return groups


@retry
@utils.no_4byte_params
def _group_update(context, group_values, group_id):
    values = group_values.copy()
    session = get_session()
    with session.begin():
        if group_id:
            group_ref = _group_get(context, group_id, session=session)
            # Don't drop created_at if we're passing it in...
            _drop_protected_attrs(models.Group, values)
            # NOTE(iccha-sethi): updated_at must be explicitly set in case
            #                   only ImageProperty table was modifited
            values['updated_at'] = timeutils.utcnow()
            query = session.query(models.Group).filter_by(
                id=group_id).filter_by(deleted=False)

            # Validate fields for groups table.
            # This is similar to what is done
            # for the query result update except that we need to do it prior
            # in this case.
            # TODO(dosaboy): replace this with a dict comprehension once py26
            #                support is deprecated.
            keys = list(values.keys())
            for k in keys:
                if k not in group_ref.to_dict():
                    del values[k]
            updated = query.update(values, synchronize_session='fetch')

            if not updated:
                msg = (_('update group_id %(group_id)s failed') %
                       {'group_id': group_id})
                raise exception.Conflict(msg)

            group_ref = _group_get(context, group_id, session=session)
        else:
            group_ref = models.Group()
            group_ref.update(values)
            _update_values(group_ref, values)
            try:
                group_ref.save(session=session)
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate("group ID %s already exists!"
                                          % values['id'])

    return _group_get(context, group_ref.id)


def group_update(context, group_id, values):
    """
    Set the given properties on an group and update it.

    :raises NotFound if group does not exist.
    """
    if group_id:
        _check_group_id(group_id)
    return _group_update(context, values, group_id)


def group_add(context, values):
    """Add an group from the values dictionary."""
    return _group_update(context, values, None)


@retry
def group_destroy(context, group_id):
    """Destroy the group or raise if it does not exist."""
    _check_group_id(group_id)
    session = get_session()
    group_hosts = _group_hosts_get(context, group_id=group_id, session=session)
    group_host_list = []
    for group_host in group_hosts:
        group_host_dict = group_host[0].to_dict()
        group_host_list.append(group_host_dict)
    if group_host_list:
        msg = "There are hosts in group '%s', "\
              "please move out of the group" % group_id
        LOG.error(msg)
        raise exception.DeleteConstrainted(msg)

    group_roles_delete(context, group_id, session)

    with session.begin():
        group_ref = _group_get(context, group_id, session=session)
        group_ref.delete(session=session)

    return group_ref


@retry
def _group_hosts_get(context, group_id=None, host_id=None, session=None):
    """Get an group_host or raise if it does not exist."""
    session = session or get_session()
    group_filter = []
    if not group_id and host_id:
        group_filter = [
            models.Host.deleted == undeleted_flag, models.Host.id == host_id,
            models.GroupHost.deleted == undeleted_flag,
            models.Host.id == models.GroupHost.host_id]
    elif group_id and not host_id:
        group_filter = [
            models.Host.deleted == undeleted_flag,
            models.GroupHost.deleted == undeleted_flag,
            models.GroupHost.group_id == group_id,
            models.Host.id == models.GroupHost.host_id]
    elif group_id and host_id:
        group_filter = [
            models.Host.deleted == undeleted_flag,
            models.GroupHost.deleted == undeleted_flag,
            models.Host.id == models.GroupHost.host_id,
            models.GroupHost.group_id == group_id,
            models.Host.id == host_id]
    else:
        group_filter = [
            models.Host.deleted == undeleted_flag,
            models.GroupHost.deleted == undeleted_flag,
            models.Host.id == models.GroupHost.host_id]
    try:
        query = session.query(models.GroupHost, models.Host).\
            filter(sa_sql.and_(*group_filter))
        group_hosts = query.all()
    except sa_orm.exc.NoResultFound:
        msg = "No group_host found with group_id=%s and host_id=%s" % (
            group_id, host_id)
        LOG.error(msg)
        raise exception.NotFound(msg)
    return group_hosts


@retry
def group_hosts_get(context, group_id=None, host_id=None, session=None):
    session = session or get_session()
    if group_id:
        _check_group_id(group_id)
    if host_id:
        _check_host_id(host_id)
    group_hosts = _group_hosts_get(context, group_id=group_id,
                                   host_id=host_id, session=session)
    group_host_list = []
    for group_host in group_hosts:
        grouphost = group_host[0].to_dict()
        role = group_host[1].to_dict()
        group_host_dict = dict(role, **grouphost)
        group_host_list.append(group_host_dict)
    return group_host_list


@retry
@utils.no_4byte_params
def group_hosts_delete(context, group_id=None, host_id=None, session=None):
    if session:
        _group_hosts_delete(context, session, group_id=group_id,
                            host_id=host_id)
    else:
        session = get_session()
        with session.begin():
            _group_hosts_delete(context, session, group_id=group_id,
                                host_id=host_id)


def _group_hosts_delete(context, session, group_id=None, host_id=None):
    """Destroy the group_host or raise if it does not exist."""
    if group_id:
        _check_group_id(group_id)
    if host_id:
        _check_host_id(host_id)
    group_hosts = _group_hosts_get(context, group_id=group_id,
                                   host_id=host_id, session=session)
    for group_host in group_hosts:
        group_host = group_host[0]
        group_host.update({'deleted': True})


@retry
@utils.no_4byte_params
def group_hosts_add(context, group_id, hosts_id):
    _check_group_id(group_id)
    # NOTE(jbresnah) values is altered in this so a copy is needed
    session = get_session()
    with session.begin():
        group_hosts_list = group_hosts_get(
            context, group_id=group_id, session=session)
        hosts_id_existed = [group_host['host_id']
                            for group_host in group_hosts_list]
        for host_id in hosts_id:
            _check_host_id(host_id)
            group_ref = models.GroupHost()
            if host_id in hosts_id_existed:
                LOG.info("Host %s has in Group %s" % (host_id, group_id))
                continue
            values = {'group_id': group_id, 'host_id': host_id}
            group_ref.update(values)
            _update_values(group_ref, values)
            group_ref.save(session=session)

    return group_hosts_get(context, group_id=group_id)


@retry
def _group_roles_get(context, group_id=None, role_id=None, session=None):
    """Get an group_role or raise if it does not exist."""
    session = session or get_session()
    role_filter = []
    if not group_id and role_id:
        role_filter = [
            models.Role.deleted == undeleted_flag, models.Role.id == role_id,
            models.GroupRole.deleted == undeleted_flag,
            models.Role.id == models.GroupRole.role_id]
    elif group_id and not role_id:
        role_filter = [
            models.Role.deleted == undeleted_flag,
            models.GroupRole.deleted == undeleted_flag,
            models.GroupRole.group_id == group_id,
            models.Role.id == models.GroupRole.role_id]
    elif group_id and role_id:
        role_filter = [
            models.Role.deleted == undeleted_flag,
            models.GroupRole.deleted == undeleted_flag,
            models.Role.id == models.GroupRole.role_id,
            models.GroupRole.group_id == group_id,
            models.Role.id == role_id]
    else:
        role_filter = [
            models.Role.deleted == undeleted_flag,
            models.GroupRole.deleted == undeleted_flag,
            models.Role.id == models.GroupRole.role_id]

    try:
        query = session.query(models.GroupRole, models.Role).\
            filter(sa_sql.and_(*role_filter))
        group_roles = query.all()
    except sa_orm.exc.NoResultFound:
        msg = "No group_role found with group_id=%s and role_id=%s" % \
              (group_id, role_id)
        LOG.error(msg)
        raise exception.NotFound(msg)
    return group_roles


def group_roles_get(context, group_id=None, role_id=None, session=None):
    if group_id:
        _check_group_id(group_id)
    group_roles = _group_roles_get(context, group_id=group_id,
                                   role_id=role_id, session=session)
    group_role_list = []
    for group_role in group_roles:
        group = group_role[0].to_dict()
        role = group_role[1].to_dict()
        group_role_dict = dict(role, **group)
        group_role_list.append(group_role_dict)
    return group_role_list


@retry
@utils.no_4byte_params
def group_roles_delete(context, group_id, role_id, session=None):
    """Destroy the group_role or raise if it does not exist."""
    if session:
        group_roles = _group_roles_get(context, group_id, role_id,
                                       session=session)
        for group_role in group_roles:
            group_role = group_role[0]
            group_role.update({'deleted': True})
    else:
        session = get_session()
        group_roles = _group_roles_get(context, group_id, role_id,
                                       session=session)
        for group_role in group_roles:
            group_role_meta = group_role[0]
            group_role_meta.delete(session=session)


@retry
@utils.no_4byte_params
def group_roles_add(context, group_id, roles_id=[]):
    _check_group_id(group_id)
    # NOTE(jbresnah) values is altered in this so a copy is needed
    session = get_session()
    with session.begin():
        group_roles_list = group_roles_get(
            context, group_id=group_id, session=session)
        roles_id_existed = [group_role['role_id']
                            for group_role in group_roles_list]
        for role_id in roles_id:
            group_ref = models.GroupRole()
            _check_role_id(role_id)
            if role_id in roles_id_existed:
                LOG.info("Role %s has in Group %s" % (role_id, group_id))
                continue
            values = {'group_id': group_id, 'role_id': role_id}
            group_ref.update(values)
            _update_values(group_ref, values)
            group_ref.save(session=session)

    return group_roles_get(context, group_id=group_id)


@retry
def move_hosts_to_group(context, dest_group_id, move_meta):
    '''
        move_meta = {src_group_id: [host_id1, host_id2]}
    '''
    session = get_session()
    with session.begin():
        for src_group_id, hosts in move_meta.items():
            group_hosts_refs = session.query(models.GroupHost). \
                filter_by(group_id=src_group_id). \
                filter(models.GroupHost.host_id.in_(hosts)). \
                filter_by(deleted=False)
            for group_hosts_ref in group_hosts_refs:
                group_hosts_ref.group_id = dest_group_id


def _check_external_static_route_id(route_id):
    """
    check if the given route id is valid before executing operations. For
    now, we only check its length. The original purpose of this method is
    wrapping the different behaviors between MySql and DB2 when the route id
    length is longer than the defined length in database model.
    :param route_id: The id of the route we want to check
    :return: Raise NoFound exception if given route id is invalid
    """

    if (route_id and len(route_id) >
            models.ExternalStaticRoute.id.property.columns[0].type.length):
        raise exception.NotFound()


@retry
@utils.no_4byte_params
def external_static_route_get(context, route_id, session=None):
    """Get an external_static_route or raise if it does not exist."""

    _check_external_static_route_id(route_id)
    session = session or get_session()
    try:
        query = \
            session.query(models.ExternalStaticRoute).filter_by(
                id=route_id).filter_by(deleted=False)
        external_static_route = query.one()
    except sa_orm.exc.NoResultFound:
        msg = "No external_static_route found with ID %s" % route_id
        LOG.debug(msg)
        raise exception.NotFound(msg)

    return external_static_route


@retry
@utils.no_4byte_params
def _external_static_routes_get(context, master_ids=None,
                                filters=None, session=None):
    """Get an external static routes."""

    filters = filters if filters else {}
    if 'deleted' not in filters:
        filters.update({'deleted': False})
    session = session or get_session()
    if master_ids:
        query = \
            session.query(models.ExternalStaticRoute).filter(
                models.ExternalStaticRoute.master_id.in_(
                    master_ids)).filter_by(**filters)
    else:
        query = \
            session.query(models.ExternalStaticRoute).filter_by(**filters)
    external_static_routes = query.all()
    return external_static_routes


@retry
def external_static_routes_get(context, master_ids=None, filters=None):
    """Get an external static routes."""
    session = get_session()
    external_static_routes = _external_static_routes_get(
        context, master_ids, filters, session=session)
    routes_dict = {}
    for route in external_static_routes:
        route_dict = route.to_dict()
        master_id = route_dict['master_id']
        if not routes_dict.get(master_id):
            routes_dict[master_id] = [route_dict]
        else:
            routes_dict[master_id].append(route_dict)
    return routes_dict


@retry
@utils.no_4byte_params
def external_static_routes_delete(context, master_ids,
                                  filters=None, session=None):
    filters = filters if filters else {}
    if session:
        routes = _external_static_routes_get(context, master_ids,
                                             filters, session=session)
        for route in routes:
            route.update({'deleted': 1})
    else:
        session = get_session()
        routes = _external_static_routes_get(context, master_ids,
                                             filters, session=session)
        with session.begin():
            for route in routes:
                route.delete(session=session)


def _check_external_static_routes_meta(context, route_master_obj, values_dict):
    support_route_master = 'host'
    if route_master_obj not in support_route_master:
        msg = "Don't support add route for %s" % route_master_obj
        LOG.error(msg)
        raise exception.Forbidden(msg)

    all_check_pass_master_ids = []
    for master_id in values_dict:
        values = values_dict[master_id]
        for value in values:
            if not value.get('cidr'):
                msg = ("'cidr' must be given when add route for %s"
                       % master_id)
                LOG.error(msg)
                raise exception.Forbidden(msg)
            if route_master_obj == 'host':
                host_id = master_id
                if host_id not in all_check_pass_master_ids:
                    _host_get(context, host_id)
                    all_check_pass_master_ids.append(host_id)


@retry
@utils.no_4byte_params
def external_static_routes_update(context, route_master_obj,
                                  values_dict, filters=None):
    """
    :param context: Request context
    :route_master_obj: which object the routes add for, now only support 'host'
    :param values_dict: A dict of routes to add
    """
    filters = filters if filters else {}
    all_master_ids = values_dict.keys()
    if not all_master_ids:
        LOG.info("No master id given, ignore to update external static route")
        return
    _check_external_static_routes_meta(
        context, route_master_obj, values_dict)
    session = get_session()
    with session.begin():
        external_static_routes_delete(context, all_master_ids,
                                      filters, session=session)
        for master_id in values_dict:
            values = values_dict[master_id]
            for value in values:
                value['master_id'] = master_id
                external_static_route_ref = models.ExternalStaticRoute()
                external_static_route_ref.update(value)
                _update_values(external_static_route_ref, value)
                external_static_route_ref.save(session=session)


def _check_external_static_routes_add(context, routes, hosts):

    config_dict = {}
    db_routes = external_static_routes_get(context, hosts)
    for host_id in db_routes:
        route_list = db_routes.get(host_id)
        for route in route_list:
            db_gateway = route.get('gateway', '') or ''
            route_info = route['cidr'] + ',' + db_gateway
            if host_id not in config_dict:
                config_dict[host_id] = set([route_info])
            else:
                config_dict[host_id].add(route_info)

    if not routes:
        msg = "route info must be given when add route for %s"\
            % hosts
        LOG.error(msg)
        raise exception.Forbidden(msg)
    for route in routes:
        if (not (route.get("cidr") and route.get("gateway"))
                and route.get('net_type') == 'ctrlplane'):
            msg = ("'cidr, gateway' must be given when add route for %s"
                   % hosts)
            LOG.error(msg)
            raise exception.Forbidden(msg)
        param_gateway = route.get('gateway', '') or ''
        route_str = route['cidr'] + ',' + param_gateway
        for host in hosts:
            if config_dict.get(host) and route_str in config_dict.get(host):
                msg = (" cidr: %s, gateway: %s is already exist,"
                       " please modify it or reselect hosts!"
                       % (route['cidr'], param_gateway))
                LOG.error(msg)
                raise exception.Forbidden(msg)


@retry
@utils.no_4byte_params
def external_static_routes_add(context, routes, hosts):
    if not hosts:
        LOG.info("No host id given, ignore to add external static route")
        return
    _check_external_static_routes_add(context, routes, hosts)
    session = get_session()
    with session.begin():
        for host_id in hosts:
            for route in routes:
                route['master_id'] = host_id
                LOG.info("master_id: %s", host_id)
                external_static_route_ref = models.ExternalStaticRoute()
                external_static_route_ref.update(route)
                _update_values(external_static_route_ref, route)
                external_static_route_ref.save(session=session)


@retry
def vips_ex_detail(context, values):
    session = get_session()
    try:
        query = session.query(
            models.Vip, models.Role, models.Network).filter(
            models.Role.id == models.Vip.role_id,
            models.Network.id == models.Vip.network_id).filter_by(
            deleted=False)
        if values.get('id'):
            query = query.filter_by(id=values.get('id'))
        if values.get('role_id'):
            query = query.filter_by(role_id=values.get('role_id'))
        if values.get('network_id'):
            query = query.filter_by(network_id=values.get('network_id'))
        vips_detail = []
        for ref in query.all():
            vip_detail = {
                "id": ref.Vip.id,
                "domain_name": ref.Vip.domain_name,
                "role_id": ref.Vip.role_id,
                "network_id": ref.Vip.network_id,
                "vip": ref.Vip.vip
            }
            vip_detail['role_name'] = ref.Role.name
            vip_detail['network_name'] = ref.Network.name
            vip_detail['network_type'] = ref.Network.network_type
            vip_detail['gateway'] = ref.Network.gateway
            vip_detail['vlan_id'] = ref.Network.vlan_id
            vip_detail['cidr'] = ref.Network.cidr
            vips_detail.append(vip_detail)
    except sa_orm.exc.NoResultFound as e:
        msg = "No vip found with meta:%s" % values
        LOG.exception("%s: %s" % (msg, e))
        raise exception.NotFound(msg)
    return vips_detail


@retry
def vips_get(context, values,
             force_show_deleted=False):
    session = get_session()
    vips = _vip_get(context, values.get('id', ''), values.get('role_id', ''), values.get('network_id', ''),
                    session=session, force_show_deleted=force_show_deleted)
    return vips


@retry
def _vip_get(context, id=None, role_id=None, network_id=None,
             session=None, force_show_deleted=False):
    filter = {'deleted': force_show_deleted}
    if id:
        filter['id'] = id
    if role_id:
        filter['role_id'] = role_id
    if network_id:
        filter['network_id'] = network_id
    session = session or get_session()
    try:
        query = session.query(models.Vip).filter_by(**filter)
        vips = query.all()
    except sa_orm.exc.NoResultFound:
        msg = "No vip found with id=%s, network_id=%s and role_id=%s"\
            % (id, network_id, role_id)
        LOG.error(msg)
        raise exception.NotFound(msg)
    return vips


@retry
@utils.no_4byte_params
def vip_set(context, values, session=None):
    session = session or get_session()
    return _vip_set(context, values, session=session)


@retry
def _vip_set(context, values, session=None):
    session = session or get_session()
    if values.get('vip'):
        values['vip'] = utils.get_format_ip(values['vip'])
    with session.begin():
        filter = {'deleted': False}
        if values.get('id'):
            filter['id'] = values['id']
        elif values.get('role_id') and values.get('network_id'):
            filter.update({'role_id': values['role_id'],
                           'network_id': values['network_id']})
        else:
            msg = "id or role_id,network_id must be given when set vip,"\
                  " error data: %s" % values
            LOG.error(msg)
            raise exception.Invalid(msg)

        global_config = global_config_get(context)
        tcf_scenario_id = global_config.get('tcf_scenario_id')
        infranw_mode, is_external_slb =\
            get_overlay_params_from_global_config(session)

        query = session.query(models.Vip).filter_by(**filter).\
            filter_by(deleted=False)
        if query.all() != []:
            vip_id = query.all()[0].id
            vip_ref = _vip_get(context, vip_id, session=session)[0]
            if (values.get('vip') and
                    not (tcf_scenario_id in ['6'] and
                         infranw_mode == "overlay" and
                         is_external_slb in ['true', True])):
                cidrs = _get_network_cidr_list(session, vip_ref.network_id)
                cidr = get_cidr_by_ref_ip(cidrs, values['vip'])[0]
                netmask = utils.cidr_to_netmask(cidr)
                values['vip'] = \
                    utils.validate_ip_addr(values['vip'], netmask)
            keys = values.keys()
            refer_keys = copy.copy(list(keys))
            for k in refer_keys:
                if k not in vip_ref.to_dict():
                    del values[k]
            updated = query.update(values, synchronize_session='fetch')
            if not updated:
                msg = (_('update vip_id %(vip_id)s failed') %
                       {'vip_id': vip_id})
                raise exception.Conflict(msg)
        else:
            _check_role_id(values['role_id'])
            _check_network_id(values['network_id'])
            if (values.get('vip') and not (tcf_scenario_id in ['6'] and
                                           infranw_mode == "overlay")):
                cidrs = _get_network_cidr_list(session, values['network_id'])
                cidr = get_cidr_by_ref_ip(cidrs, values['vip'])[0]
                netmask = utils.cidr_to_netmask(cidr)
                values['vip'] = \
                    utils.validate_ip_addr(values['vip'], netmask)
            vip_ref = models.Vip()
            vip_ref.update(values)
            _update_values(vip_ref, values)
            vip_ref.save(session=session)

    return _vip_get(context, vip_ref.id)


@retry
@utils.no_4byte_params
def vip_delete(context, id=None, role_id=None,
               network_id=None, session=None):
    _vip_delete(context, id=id, role_id=role_id,
                network_id=network_id, session=session)


@retry
def _vip_delete(context, id=None, role_id=None,
                network_id=None, session=None):
    """Destroy the group_role or raise if it does not exist."""
    if session:
        vips = _vip_get(context, id, role_id, network_id, session=session)
        for vip in vips:
            vip.update({'deleted': True})
            vip.save(session=session)
    else:
        session = get_session()
        vips = _vip_get(context, id, role_id, network_id)
        with session.begin():
            for vip in vips:
                vip_meta = vip
                vip_meta.delete(session=session)


@retry
def backup_encryption_strategy_get(context, values,
                                   force_show_deleted=False):
    session = get_session()
    backup_encryption_strategy = _backup_encryption_strategy_get(
        context, values.get('id', ''), session=session,
        force_show_deleted=force_show_deleted)
    return backup_encryption_strategy


@retry
def _backup_encryption_strategy_get(context, id=None, session=None,
                                    force_show_deleted=False):
    filter = {'deleted': force_show_deleted}
    if id:
        filter['id'] = id
    session = session or get_session()
    try:
        query = session.query(
            models.BackupEncryptionStrategy).filter_by(**filter)
        backup_encryption_strategy = query.all()
    except sa_orm.exc.NoResultFound:
        msg = "No backup encryption strategy found with id=%s" % id
        LOG.error(msg)
        raise exception.NotFound(msg)
    return backup_encryption_strategy


@retry
@utils.no_4byte_params
def backup_encryption_strategy_set(context, values):
    session = get_session()
    return _backup_encryption_strategy_set(context, values, session=session)


@retry
def _backup_encryption_strategy_set(context, values, session=None):
    session = session or get_session()
    with session.begin():
        filter = {'deleted': False}
        query = session.query(models.BackupEncryptionStrategy).\
            filter_by(**filter).filter_by(deleted=False)
        if query.all() != []:
            backup_encryption_strategy_id = query.all()[0].id
            backup_encryption_strategy_ref = _backup_encryption_strategy_get(
                context, backup_encryption_strategy_id, session=session)[0]
            keys = values.keys()
            for k in keys:
                if k not in backup_encryption_strategy_ref.to_dict():
                    del values[k]
            updated = query.update(values, synchronize_session='fetch')
            if not updated:
                msg = (_('update backup encryption strategy failed'))
                raise exception.Conflict(msg)
        else:
            backup_encryption_strategy_ref = models.BackupEncryptionStrategy()
            backup_encryption_strategy_ref.update(values)
            _update_values(backup_encryption_strategy_ref, values)
            backup_encryption_strategy_ref.save(session=session)

    return _backup_encryption_strategy_get(
        context, backup_encryption_strategy_ref.id)


@retry
def backup_server_get(context, values,
                      force_show_deleted=False):
    session = get_session()
    backup_servers = _backup_server_get(context, values.get('id', ''), values.get('name', ''),
                                        session=session, force_show_deleted=force_show_deleted)
    return backup_servers


@retry
def _backup_server_get(context, id=None, name=None, session=None,
                       force_show_deleted=False):
    filter = {'deleted': force_show_deleted}
    if id:
        filter['id'] = id
    if name:
        filter['server_name'] = name
    session = session or get_session()
    try:
        query = session.query(models.BackupServer).filter_by(**filter)
        backup_servers = query.all()
    except sa_orm.exc.NoResultFound:
        msg = "No backup server found with id=%s and name=%s"\
            % (id, name)
        LOG.error(msg)
        raise exception.NotFound(msg)
    return backup_servers


@retry
@utils.no_4byte_params
def backup_server_set(context, values):
    session = get_session()
    return _backup_server_set(context, values, session=session)


@retry
def _backup_server_set(context, values, session=None):
    session = session or get_session()
    with session.begin():
        filter = {'deleted': False}
        if values.get('id'):
            filter['id'] = values['id']
        elif values.get('server_name'):
            filter['server_name'] = values['server_name']
        else:
            msg = "id or server name must be given when set backup server,"\
                  " error data: %s" % values
            LOG.error(msg)
            raise exception.Invalid(msg)

        query = session.query(models.BackupServer).filter_by(**filter).\
            filter_by(deleted=False)
        if query.all() != []:
            backup_server_id = query.all()[0].id
            backup_server_ref = _backup_server_get(
                context, backup_server_id, session=session)[0]
            keys = list(values.keys())
            for k in keys:
                if k not in backup_server_ref.to_dict():
                    del values[k]
            updated = query.update(values, synchronize_session='fetch')
            if not updated:
                msg = (_('update backup server id %s failed') %
                       {'backup_server_id': backup_server_id})
                raise exception.Conflict(msg)
        else:
            backup_server_ref = models.BackupServer()
            backup_server_ref.update(values)
            _update_values(backup_server_ref, values)
            backup_server_ref.save(session=session)

    return _backup_server_get(context, backup_server_ref.id)


@utils.no_4byte_params
def backup_server_delete(context, id=None, name=None):
    _backup_server_delete(context, id=id, name=name)


@retry
def _backup_server_delete(context, id=None, name=None):
    try:
        session = get_session()
        backup_servers = _backup_server_get(
            context, id, name, session=session)
        with session.begin():
            for backup_server in backup_servers:
                backup_server_meta = backup_server
                backup_server_meta.delete(session=session)
    except sa_orm.exc.NoResultFound:
        msg = "No server found with ID %s, Name %s" % (id, name)
        LOG.debug(msg)
        raise exception.NotFound(msg)


@retry
def update_vm_backup_record(ctl_host_id, values):
    session = get_session()
    update_keys = ['storage_host_id', 'storage_path', 'messages', 'status']
    query_ref = session.query(models.VmBackup).filter_by(
        host_id=ctl_host_id).filter_by(deleted=False).first()
    if not query_ref:
        query_ref = models.VmBackup()
        query_ref.host_id = ctl_host_id
    for update_key in update_keys:
        if not values.get(update_key):
            continue
        setattr(query_ref, update_key, values.get(update_key))
    query_ref.save(session=session)
    return query_ref.to_dict()


@retry
def host_extra_info_get(context, values,
                        force_show_deleted=False):
    session = get_session()
    host_extra_infos = _host_extra_info_get(
        context, values.get('id', ''), values.get('host_id', ''),
        session=session, force_show_deleted=force_show_deleted)
    return host_extra_infos


@retry
def _host_extra_info_get(context, id=None, host_id=None, session=None,
                         force_show_deleted=False):
    filter = {'deleted': force_show_deleted}
    if id:
        filter['id'] = id
    if host_id:
        filter['host_id'] = host_id
    session = session or get_session()
    try:
        query = session.query(models.HostExtraInfo).filter_by(**filter)
        host_extra_infos = query.all()
    except sa_orm.exc.NoResultFound:
        msg = "No host extra info found with id=%s and host_id=%s"\
            % (id, host_id)
        LOG.error(msg)
        raise exception.NotFound(msg)
    return host_extra_infos


@retry
@utils.no_4byte_params
def host_extra_info_set(context, values):
    session = get_session()
    return _host_extra_info_set(context, values, session=session)


@retry
def _host_extra_info_set(context, values, session=None):
    session = session or get_session()
    with session.begin():
        filter = {'deleted': False}
        if values.get('id'):
            filter['id'] = values['id']
        elif values.get('host_id'):
            filter['host_id'] = values['host_id']
        else:
            msg = "id or host id must be given when set host extra info,"\
                  " error data: %s" % values
            LOG.error(msg)
            raise exception.Invalid(msg)

        query = session.query(models.HostExtraInfo).filter_by(**filter).\
            filter_by(deleted=False)
        if query.all() != []:
            host_extra_info_id = query.all()[0].id
            host_extra_info_ref = _host_extra_info_get(
                context, host_extra_info_id, session=session)[0]
            keys = values.keys()
            for k in keys:
                if k not in host_extra_info_ref.to_dict():
                    del values[k]
            updated = query.update(values, synchronize_session='fetch')
            if not updated:
                msg = (_('update host_extra_info id %s failed') %
                       {'host_extra_info_id': host_extra_info_id})
                raise exception.Conflict(msg)
        else:
            host_extra_info_ref = models.HostExtraInfo()
            host_extra_info_ref.update(values)
            _update_values(host_extra_info_ref, values)
            host_extra_info_ref.save(session=session)

    return _host_extra_info_get(context, host_extra_info_ref.id)


@utils.no_4byte_params
def host_extra_info_delete(context, id=None, host_id=None):
    _host_extra_info_delete(context, id=id, host_id=host_id)


@retry
def _host_extra_info_delete(context, id=None, host_id=None):
    try:
        session = get_session()
        host_extra_infos = _host_extra_info_get(
            context, id, host_id, session=session)
        with session.begin():
            for host_extra_info in host_extra_infos:
                host_extra_info_meta = host_extra_info
                host_extra_info_meta.delete(session=session)
    except sa_orm.exc.NoResultFound:
        msg = "No host_extra_info found with ID %s, HostId %s" \
            % (id, host_id)
        LOG.debug(msg)
        raise exception.NotFound(msg)


@retry
def paas_node_get(context, values, force_show_deleted=False):
    session = get_session()
    paas_nodes = _paas_node_get(
        context, values,
        session=session, force_show_deleted=force_show_deleted)
    return paas_nodes


@retry
def _paas_node_get(context, values, session=None,
                   force_show_deleted=False):
    paas_nodes = []
    filter = {'deleted': force_show_deleted}
    if values.get("node_uuid"):
        filter['node_uuid'] = values["node_uuid"]
    if values.get("host_id"):
        filter['host_id'] = values["host_id"]
    if values.get('kubernetes_cluster'):
        filter['kubernetes_cluster'] = values["kubernetes_cluster"]
    session = session or get_session()
    try:
        query = session.query(models.PaasNode).filter_by(**filter)
        paas_nodes = query.all()
    except sa_orm.exc.NoResultFound:
        msg = "No paas node found with filter=%s"\
            % filter
        LOG.error(msg)
        raise exception.NotFound(msg)
    return paas_nodes


@retry
@utils.no_4byte_params
def paas_node_set(context, values):
    session = get_session()
    return _paas_node_set(context, values, session=session)


@retry
def _paas_node_set(context, values, session=None):
    session = session or get_session()
    with session.begin():
        filter = {'deleted': False}
        if values.get('host_id'):
            filter['host_id'] = values['host_id']
        elif values.get('node_uuid'):
            filter['node_uuid'] = values['node_uuid']
        else:
            msg = "node_uuid or host id must be given when set paas node,"\
                  " error data: %s" % values
            LOG.error(msg)
            raise exception.Invalid(msg)

        query_res = session.query(models.PaasNode).filter_by(**filter).\
            filter_by(deleted=False).all()
        if query_res:
            paas_node_ref = query_res[0]
        else:
            paas_node_ref = models.PaasNode()
        paas_node_ref.update(values)
        paas_node_ref.save(session=session)
        return paas_node_ref


@utils.no_4byte_params
def paas_node_delete(context, node_uuid=None, host_id=None):
    _paas_node_delete(context, node_uuid=node_uuid, host_id=host_id)


@retry
def _paas_node_delete(context, node_uuid=None, host_id=None):
    try:
        session = get_session()
        paas_nodes = _paas_node_get(
            context,
            {"node_uuid": node_uuid, "host_id": host_id},
            session=session)
        with session.begin():
            for paas_node in paas_nodes:
                paas_node_meta = paas_node
                paas_node_meta.delete(session=session)
    except sa_orm.exc.NoResultFound:
        msg = "No paas_node found with Node uuid %s, HostId %s" \
            % (node_uuid, host_id)
        LOG.debug(msg)
        raise exception.NotFound(msg)


# don't use this to get vip from now on. use vips_get instead
@retry
def get_role_detail_by_name(context, role_name, cluster_id=None, instance='0',
                            network_type='MANAGEMENT'):
    session = get_session()
    with session.begin():
        role_ref = session.query(models.Role).filter_by(
            name=role_name).filter_by(deleted=False).filter_by(
            type='default').filter_by(
            instance=instance).one()
        role_dict = role_ref.to_dict()
    if not role_dict.get('cluster_id'):
        LOG.info("No cluster id got for role %s" % role_name)
        return role_dict

    role_dict['vip'] = get_mgnt_vip_by_role_detail(
        context, role_dict, network_type=network_type)
    return role_dict


@retry
def get_cluster_role_detail_by_name(context, role_name, cluster_id,
                                    instance='0', network_type='MANAGEMENT'):
    session = get_session()
    roles = []
    with session.begin():
        query = session.query(models.Role).filter_by(
            name=role_name).filter_by(deleted=False).filter_by(
            type='default').filter_by(instance=instance).filter_by(
            cluster_id=cluster_id)
        try:
            query_result = query.all()
            roles.extend([role.to_dict() for role in query_result])
        except sa_orm.exc.NoResultFound:
            msg = "No role found with name:%s and cluster_id:%s" % (
                role_name, cluster_id)
            LOG.error(msg)
            raise exception.NotFound(msg)
    return roles


# only used for process old interface, if you want to get vip,
# please use vips_get
def get_mgnt_vip_by_role_detail(context, role_detail,
                                network_type='MANAGEMENT'):
    cluster_id = role_detail['cluster_id']
    default_mgnt = column_networks_get(
        context, ['id'], filters={'cluster_id': cluster_id,
                                  'network_type': network_type,
                                  'is_default_stack': 1})
    vip = ''
    if default_mgnt:
        default_mgnt = default_mgnt[0]
        role_vips = vips_get(context, {'network_id': default_mgnt['id'],
                                       'role_id': role_detail['id']})
        role_vip = role_vips[0].to_dict() if role_vips else {}
        vip = role_vip.get('vip') or ''
    else:
        LOG.info(
            "No default management network got for cluster %s" % cluster_id)
    return vip


@retry
def get_role_hosts_id(context, role_name, role_instance='0'):
    '''
    Find the id of the host with this role
    input: role_name
    return: role hosts id list
    '''
    group_hosts = set([])
    session = get_session()
    with session.begin():
        role_filter = [
            models.Role.deleted == undeleted_flag,
            models.Role.name == role_name,
            models.Role.instance == role_instance,
            models.GroupRole.deleted == undeleted_flag,
            models.GroupRole.role_id == models.Role.id,
            models.GroupHost.deleted == undeleted_flag,
            models.GroupHost.group_id == models.GroupRole.group_id,
            models.Host.deleted == undeleted_flag,
            models.Host.id == models.GroupHost.host_id]
        try:
            query = session.query(models.Role, models.GroupRole, models.GroupHost).\
                filter(sa_sql.and_(*role_filter))
            query_result = query.all()
            # query_result fomat:
            # [(<daisy.db.sqlalchemy.models.Role object at 0x3577118>,
            # <daisy.db.sqlalchemy.models.GroupRole object  at 0x3577130>,
            # <daisy.db.sqlalchemy.models.GroupHost object at 0x3577170>)]
            for res in query_result:
                group_hosts.add(res[2].host_id)
        except sa_orm.exc.NoResultFound:
            msg = "No hosts found with role %s" % role_name
            LOG.error(msg)
            raise exception.NotFound(msg)
    return list(group_hosts)


# don't reset cluster_hosts, assigned_networks
# and host_version, and host_interfaces
@retry
def reset_host(context, host_meta):
    update_hwinfo_change(context)
    host_id = host_meta['id']
    host_name = host_meta['name']
    LOG.info("Begin to reset host name='%s',id='%s'..."
             % (host_name, host_id))
    session = get_session()
    with session.begin():
        LOG.info("Delete host %s from external_static_route" % host_name)
        external_static_routes_delete(context, [host_id], session=session)
        LOG.info("Delete host %s from computer_autoscale_model" % host_name)
        _autoscale_host_delete(context, session, host_id)
        LOG.info("Delete host %s from task_host" % host_name)
        _task_host_delete(context, session, host_id)
        LOG.info("Delete host %s from group_hosts" % host_name)
        _group_hosts_delete(context, session, host_id=host_id)

        filters = {'host_id': host_id}
        LOG.info("Delete host %s from hosts_config" % host_name)
        _host_config_delete(context, session, filters)
        LOG.info("Delete host %s from host_patch_history" % host_name)
        _host_patch_history_destroy(context, session, host_id)
        LOG.info("Delete host %s from host_version_history" % host_name)
        _host_version_history_destroy(context, session, host_id)
        LOG.info("Delete host %s from host_version member" % host_name)
        delete_host_version_member(context, filters)
        LOG.info("Delete host %s from logical_volume" % host_name)
        _logical_volume_delete(context, session, filters)

        LOG.info("Reset host %s config from hosts" % host_name)
        # reset hosts table, such as isolcpus, vcpu_pin_set, dvs_high_cpuset...
        # don't reset node_type because only computer node can reset.
        reset_meta = {'os_status': 'init', 'isolcpus': '',
                      'hugepagesize': '', 'hugepages': 0,
                      'vcpu_pin_set': '', 'dvs_high_cpuset': '',
                      'os_cpus': '', 'dvs_cpus': '', 'config_set_id': '',
                      'version_patch_id': '', 'tecs_patch_id': '',
                      'dvs_config_type': '', 'dvsc_cpus': '',
                      'dvsv_cpus': '', 'dvsp_cpus': '', 'dvsblank_cpus': '',
                      'flow_mode': '', 'dvs_config_desc': '',
                      'virtio_queue_size': '', 'enable_dhcp': 0}
        _update_host_table(session, host_id, reset_meta)
        if host_meta['config_set_id']:
            LOG.info("Delete config_set_id %s from config_sets for host %s"
                     % (host_meta['config_set_id'], host_name))
            _config_set_destroy(context, session, host_meta['config_set_id'])

        LOG.info("Delete host %s from target_status" % host_name)
        _target_status_delete(context, session, host_id)
        host_compute_enhanced_configs = \
            list_compute_enhanced_configs(context, [host_id])
        host_compute_enhanced_configs_id = \
            [host_compute_enhanced_config["id"] for
             host_compute_enhanced_config in
             host_compute_enhanced_configs]
        if host_compute_enhanced_configs_id:
            delete_compute_enhanced_configs(
                context, host_compute_enhanced_configs_id)
        values = {"status": "init",
                  "messages": "reset os state to init",
                  "deleted": False,
                  "progress": 0}
        query = session.query(models.Targets).\
            filter_by(name="os").\
            filter_by(deleted=False)
        target_id = query.one()['id']
        query = session.query(models.TargetStatus).\
            filter_by(target_id=target_id).\
            filter_by(host_id=host_id)
        query.update(values, synchronize_session='fetch')
        LOG.info("Reset host %s successfully" % host_name)


@retry
def update_task_info(context, task_id, task_meta):
    session = get_session()
    task_info_keys = ['targets', 'hosts', 'messages', 'versions',
                      'silence_status', 'add_info', 'progress']
    task_query = session.query(models.Task).filter_by(id=task_id).filter_by(
        deleted=False).first()
    if not task_query:
        msg = ("task id %s is not found." % task_id)
        raise exception.Invalid(msg)
    with session.begin():
        task_info_query = session.query(models.TaskInfo).filter_by(
            task_id=task_id).filter_by(deleted=False).first()
        if not task_info_query:
            task_info_query = models.TaskInfo()
            task_info_query.task_id = task_id
        for task_info_key in task_info_keys:
            if not task_meta.get(task_info_key):
                continue
            task_info_value = task_meta.get(task_info_key)
            setattr(task_info_query, task_info_key, task_info_value)
        setattr(task_info_query, 'updated_at', timeutils.utcnow())
        task_info_query.save(session=session)


@retry
def get_task_info(context, task_id):
    session = get_session()
    task_query = session.query(models.Task).filter_by(
        id=task_id).filter_by(deleted=False).first()
    if not task_query:
        msg = ("task id %s is not found." % task_id)
        raise exception.Invalid(msg)
    task_info_query = session.query(models.TaskInfo).filter_by(
        task_id=task_id).filter_by(deleted=False).first()
    if not task_info_query:
        return {}
    return task_info_query.to_dict()


@retry
def get_task(context, task_id):
    session = get_session()
    task_query = session.query(models.Task).filter_by(id=task_id).\
        filter_by(deleted=False).first()
    if not task_query:
        return {}
    return task_query.to_dict()


@retry
def delete_task_info(context, task_id):
    session = get_session()
    task_query = session.query(models.Task).filter_by(id=task_id).\
        filter_by(deleted=False).first()
    if not task_query:
        msg = ("task id %s is not found." % task_id)
        raise exception.Invalid(msg)
    task_info_query = session.query(models.TaskInfo).filter_by(
        task_id=task_id).filter_by(deleted=False).first()
    if not task_info_query:
        msg = ('No task info on task %s existed.' % task_id)
        raise exception.Invalid(msg)
    task_info_query.deleted = 1
    task_info_query.save(session=session)


@retry
def update_task_add_info(context, task_id, value):
    session = get_session()
    with session.begin():
        task_info_query = session.query(models.TaskInfo).filter_by(
            task_id=task_id).filter_by(deleted=False).first()
        if not task_info_query:
            task_info_query = models.TaskInfo()
            task_info_query.task_id = task_id
            task_info_query.add_info = {}
        task_info_query.updated_at = timeutils.utcnow()
        add_info = copy.deepcopy(task_info_query.add_info)
        add_info.update(value)
        setattr(task_info_query, 'add_info', add_info)
        task_info_query.save(session=session)
    return task_info_query.add_info


@retry
@utils.no_4byte_params
def udpate_hosts_columns(context, update_hosts):
    # TODO: Modifying the Function Name，udpate->update
    '''
        update_hosts = {'host_id1': {'node_type': 'ctrl', 'name': 'host1'},
                        'host_id1': {'node_type': 'cpt', 'name': 'host2',
                                     'tecs_daisy_host': 0}}
    '''
    update_hwinfo_change(context)
    session = get_session()
    with session.begin():
        host_refs = session.query(models.Host).filter_by(deleted=False).\
            filter(models.Host.id.in_(update_hosts.keys())).all()
        for host_ref in host_refs:
            host_value = update_hosts[host_ref.id]
            _filter_out_enhanced_params(host_value)
            host_ref.update(host_value)


@retry
def add_hosts_to_cluster(context, cluster_id, hosts):
    update_hwinfo_change(context)
    session = get_session()
    existed_hosts = session.query(models.ClusterHost.host_id).filter_by(
        deleted=False).filter_by(cluster_id=cluster_id).filter(
        models.Host.id.in_(hosts)).all()
    existed_hosts = [existed_host[0] for existed_host in existed_hosts]
    for host in hosts:
        if host in existed_hosts:
            continue
        new_cluster_host = models.ClusterHost()
        new_cluster_host.cluster_id = cluster_id
        new_cluster_host.host_id = host
        new_cluster_host.save(session=session)


@retry
def add_networks_to_cluster(context, cluster_id, network_id_list):
    session = get_session()
    existed_networks = session.query(models.ClusterNetwork.network_id).filter_by(deleted=False).\
        filter_by(cluster_id=cluster_id).filter(
            models.Network.id.in_(network_id_list)).all()
    existed_network_id_list = [existed_network[0]
                               for existed_network in existed_networks]
    for network_id in network_id_list:
        if network_id in existed_network_id_list:
            continue
        new_cluster_network = models.ClusterNetwork()
        new_cluster_network.cluster_id = cluster_id
        new_cluster_network.network_id = network_id
        new_cluster_network.save(session=session)


@retry
def check_bios_raid_task(context):
    session = get_session()
    bios_task = session.query(models.Task).filter_by(deleted=False).\
        filter_by(type='Bios_Raid_Config').filter_by(status='processing')
    if bios_task.first():
        return True
    return False


@retry
def check_discovering_hosts(context):
    session = get_session()
    discovering_hosts = session.query(models.DiscoverHost).filter_by(deleted=False).\
        filter_by(status='DISCOVERING').first()
    if discovering_hosts:
        return True
    return False


########## Silence Common functions##########

@retry
def get_hosts_status_by_targetname(context, target_name, hosts_id=None):
    session = get_session()
    target_ref = session.query(models.Targets).filter_by(deleted=False).\
        filter_by(name=target_name).first()
    if not target_ref:
        return {}
    else:
        target_id = target_ref.id
    target_status_refs = session.query(models.TargetStatus).filter_by(deleted=False).\
        filter_by(target_id=target_id)
    if hosts_id:
        hosts_id = [hosts_id] if isinstance(hosts_id, str) else hosts_id
        target_status_refs = target_status_refs.filter(
            models.TargetStatus.host_id.in_(hosts_id)).all()
    else:
        target_status_refs = target_status_refs.all()
    targets_status = [target_status_ref.to_dict()
                      for target_status_ref in target_status_refs]
    host_target_status = {}
    for target_status in targets_status:
        if not target_status.get("progress"):
            target_status["progress"] = 0
        if not target_status.get("messages"):
            target_status["messages"] = ""
        host_target_status[target_status['host_id']] = target_status
    return host_target_status


@retry
def init_failed_status_by_targetname(context, target_name, hosts_id=None):
    session = get_session()
    target_ref = session.query(models.Targets).filter_by(deleted=False).\
        filter_by(name=target_name).first()
    if not target_ref:
        return
    else:
        target_id = target_ref.id
    target_status_refs = session.query(models.TargetStatus).filter_by(deleted=False).\
        filter_by(target_id=target_id)
    if hosts_id:
        target_status_refs = target_status_refs.filter(
            models.TargetStatus.host_id.in_(hosts_id)).all()
    else:
        target_status_refs = target_status_refs.all()
    for target_status_ref in target_status_refs:
        if target_status_ref.status in ["install-failed", "operate-failed"]:
            target_status_ref.last_status = target_status_ref.status
            target_status_ref.status = 'init'


def update_silence_task_value(task_id, key, value):
    return update_silence_task(None, task_id, {key: value})


@retry
def update_silence_task(context, task_id, task_meta: dict):
    session = get_session()
    silence_task_refs = session.query(models.SilenceTask).\
        filter_by(deleted=False).filter_by(task_id=task_id).filter(
            models.SilenceTask.key.in_(list(task_meta.keys()))).all()

    update_keys = []
    for silence_task_ref in silence_task_refs:
        silence_task_ref.value = task_meta[silence_task_ref.key]
        silence_task_ref.updated_at = timeutils.utcnow()
        silence_task_ref.save(session=session)
        update_keys.append(silence_task_ref.key)
    for k, v in task_meta.items():
        if k in update_keys:
            continue
        silence_task_ref = models.SilenceTask()
        silence_task_ref.key = k
        silence_task_ref.value = v
        silence_task_ref.task_id = task_id
        silence_task_ref.save(session=session)


@retry
def update_silence_host(context, task_id, host_metas):
    '''
    host_metas = {
        "host_id1": {
            "current_step": "value",
            "progress": "value"
        },
        "host_id2": {
            "current_step": "value",
            "progress": "value"
        },
        ...
    }
    '''
    session = get_session()
    with session.begin():
        silence_host_refs = session.query(models.TaskHost).filter_by(deleted=False).\
            filter_by(task_id=task_id).filter(models.TaskHost.host_id.in_(host_metas.keys())).\
            all()
        for silence_host_ref in silence_host_refs:
            value = host_metas.get(silence_host_ref.host_id)
            silence_host_ref.update(value)


@retry
def get_silence_hosts(context, task_id, current_steps=None):
    """
    current_steps = ['OS/TECS Install', 'Tecs Config']
    """
    session = get_session()
    if current_steps:
        if isinstance(current_steps, (list, set)):
            current_steps = current_steps
        else:
            try:
                current_steps = current_steps.split(',')
            except Exception:
                return []
    if not current_steps:
        silence_hosts_refs = session.query(models.TaskHost).filter_by(deleted=False).\
            filter_by(task_id=task_id).all()
    else:
        silence_hosts_refs = session.query(models.TaskHost).filter_by(deleted=False).\
            filter_by(task_id=task_id).\
            filter(models.TaskHost.current_step.in_(current_steps)).all()
    silence_hosts = [silence_hosts_ref.to_dict()
                     for silence_hosts_ref in silence_hosts_refs]
    return silence_hosts


def get_silence_task_value(task_id, key, default=None):
    return get_silence_task_meta(None, task_id, keys=[key]).get(key, default)


@retry
def get_silence_task_meta(context, task_id, keys=None):
    session = get_session()
    if isinstance(keys, str):
        keys = keys.split(',')
    elif isinstance(keys, (list, set)):
        keys = keys
    else:
        keys = []
    silence_task_refs = session.query(models.SilenceTask).filter_by(
        deleted=False).filter_by(task_id=task_id)
    if keys:
        silence_task_refs = silence_task_refs.filter(
            models.SilenceTask.key.in_(keys)).all()
    else:
        silence_task_refs = silence_task_refs.all()
    silence_task_meta = {}
    for silence_task_ref in silence_task_refs:
        silence_task_meta[silence_task_ref.key] = silence_task_ref.value
    return silence_task_meta


@retry
def filter_silence_task_by_key(filter_key):
    if not isinstance(filter_key, str):
        return []
    session = get_session()
    tasks = session.query(models.SilenceTask).filter_by(
        deleted=False).filter_by(key=filter_key).all()
    return [task.to_dict() for task in tasks]

########## Silence Common End##########


@retry
def get_clovestorage_clusters(context):
    session = get_session()
    query = session.query(models.Cluster).filter_by(deleted=False).\
        filter_by(type='CloveStorage')
    cluster_ids = query.all()
    cluster_ids = [cluster_id.get('id') for cluster_id in cluster_ids]
    return cluster_ids


@retry
def get_backends_versions(context, hosts_id=None, backends=None, session=None):
    session = session or get_session()
    try:
        version_filter = [
            models.Targets.deleted == undeleted_flag,
            models.HostVersions.deleted == undeleted_flag,
            models.Version.deleted == undeleted_flag,
            models.Host.deleted == undeleted_flag,
            models.Host.id == models.HostVersions.host_id,
            models.Targets.id == models.Version.target_id,
            models.HostVersions.version_id == models.Version.id]
        query = session.query(models.Host, models.Targets, models.HostVersions,
                              models.Version).\
            filter(sa_sql.and_(*version_filter))
        if hosts_id:
            query = query.filter(models.Host.id.in_(hosts_id))
        if backends:
            query = query.filter(models.Targets.name.in_(backends))
        hosts_verison_map = {}
        for item in query.all():
            if item.Version.id not in hosts_verison_map.keys():
                hosts_verison_map[item.Version.id] = \
                    {'id': item.Version.id,
                     'name': item.Version.name,
                     'target_id': item.Version.target_id,
                     'type': item.Version.type,
                     'backend': item.Targets.name,
                     'hosts': []}
            hosts_verison_map[item.Version.id]['hosts'].append(item.Host.id)
    except sa_orm.exc.NoResultFound:
        msg = "No host version found"
        LOG.debug(msg)
        raise exception.NotFound(msg)
    return hosts_verison_map


@retry
def get_all_group_infos(context, cluster_id):
    session = get_session()
    query = session.query(models.Group).filter_by(deleted=False).\
        filter_by(cluster_id=cluster_id)
    group_infos = query.all()
    group_infos = [group_info for group_info in group_infos]
    return group_infos


@retry
def get_hosts_by_group_id(context, group_id):
    session = get_session()
    query = session.query(models.GroupHost).filter_by(deleted=False).\
        filter_by(group_id=group_id)
    hosts = query.all()
    host_ids = [host.get('host_id') for host in hosts]
    return host_ids


@retry
def get_roles_ids_by_group_id(context, group_id):
    session = get_session()
    query = session.query(models.GroupRole).filter_by(deleted=False).\
        filter_by(group_id=group_id)
    roles_infos = query.all()
    role_ids = [role.get('role_id') for role in roles_infos]
    return role_ids


@retry
def get_group_id_by_role_id(context, role_id):
    session = get_session()
    query = session.query(models.GroupRole).filter_by(deleted=False).\
        filter_by(role_id=role_id)
    group_infos = query.all()
    group_id = [group_info.get('group_id') for group_info in group_infos]
    if group_id:
        group_id = group_id[0]
    return group_id


@retry
def get_role_info_by_id(context, role_id):
    session = get_session()
    query = session.query(models.Role).filter_by(deleted=False).\
        filter_by(id=role_id)
    role_info = query.all()[0]
    return role_info


@retry
def create_subcription(context, subcript_meta):
    session = get_session()
    with session.begin():
        subcription_ref = models.Subcription()
        subcript_meta = subcript_meta.copy()
        subcription_ref.update(subcript_meta)
        _update_values(subcription_ref, subcript_meta)
        try:
            subcription_ref.save(session=session)
        except db_exception.DBDuplicateEntry:
            raise exception.Duplicate("subcription ID %s already exists!")
    return subcript_meta


@retry
def delete_subcription(context, nfvoid):
    session = get_session()
    query = session.query(models.Subcription).filter_by(
        nfvoid=nfvoid).filter_by(deleted=False)
    subcription_ref = query.all()
    for subcription in subcription_ref:
        subcription.delete(session=session)


@retry
def get_subcription_list(context):
    session = get_session()
    query = session.query(models.Subcription).filter_by(deleted=False)
    Subcriptions = query.all()
    subcript_infos = [subcript_info for subcript_info in Subcriptions]
    return subcript_infos


@retry
@utils.no_4byte_params
def ironic_switch_set(context, values):
    session = get_session()
    return _ironic_switch_set(context, values, session=session)


@retry
def _ironic_switch_set(context, values, session=None):
    session = session or get_session()
    with session.begin():
        filter = {'deleted': False}
        if values.get('id'):
            filter['id'] = values['id']
        elif values.get('switch_id'):
            filter.update({'switch_id': values['switch_id']})
        else:
            msg = "id or switch_id must be given when set switch config,"\
                  " error data: %s" % values
            LOG.error(msg)
            raise exception.Invalid(msg)

        query = session.query(models.IronicSwitch).filter_by(**filter).\
            filter_by(deleted=False)
        if query.all() != []:
            id = query.all()[0].id
            switch_ref = _ironic_switch_get(context, id=id, session=session)[0]
            keys = values.keys()
            for k in keys:
                if k not in switch_ref:
                    del values[k]
            updated = query.update(values, synchronize_session='fetch')
            if not updated:
                msg = (_('update switch config %s failed') %
                       {'id': id, 'values': values})
                raise exception.Conflict(msg)
        else:
            del values['id']
            switch_ref = models.IronicSwitch()
            switch_ref.update(values)
            _update_values(switch_ref, values)
            switch_ref.save(session=session)
    return _ironic_switch_get(context, id=switch_ref['id'], session=session)[0]


@retry
def ironic_switch_get(context, values):
    session = get_session()
    return _ironic_switch_get(context, id=values.get('id'), switch_id=values.get('switch_id'),
                              mgnt_ip=values.get('mgnt_ip'), session=session)


@retry
def _ironic_switch_get(context, id=None, switch_id=None, mgnt_ip=None,
                       session=None, force_show_deleted=False):
    session = session or get_session()
    filter = {'deleted': force_show_deleted}
    if id:
        filter['id'] = id
    if switch_id:
        filter['switch_id'] = switch_id
    if mgnt_ip:
        filter['mgnt_ip'] = mgnt_ip
    try:
        query = session.query(models.IronicSwitch).filter_by(**filter)
        switch_configs = query.all()
    except sa_orm.exc.NoResultFound:
        msg = "No switch config found with id=%s, switch_id=%s, mgnt_ip=%s"\
            % (id, switch_id, mgnt_ip)
        LOG.error(msg)
        raise exception.NotFound(msg)
    return [switch_config.to_dict() for switch_config in switch_configs]


@retry
def delete_ironic_switch(context, values):
    session = get_session()
    _delete_ironic_switch(context, id=values.get('id'),
                          switch_id=values.get('switch_id'), session=session)


def _delete_ironic_switch(context, id=None, switch_id=None, session=None):
    try:
        filter = {'deleted': False}
        if id:
            filter.update({'id': id})
        elif switch_id:
            filter.update({'switch_id': switch_id})
        else:
            msg = "id or switch_id must be given when del switch config"
            LOG.error(msg)
            raise exception.Invalid(msg)
        query = session.query(models.IronicSwitch).filter_by(**filter)
        switch_configs = query.all()
        for switch_config in switch_configs:
            switch_config.delete(session=session)
    except sa_orm.exc.NoResultFound:
        msg = "No switch config found by filter %s" % filter
        LOG.debug(msg)
        raise exception.NotFound(msg)


def get_deploy_target(context):
    """
    this function judge whether OnlyCloveStorage
    """
    global_cfg = global_config_get(context)
    service_set = global_cfg.get('service_set', [])
    deploy_target = ''
    if 'os' not in service_set and 'ceph' in service_set:
        deploy_target = 'CloveStorage'
    LOG.info('deploy_target %s' % deploy_target)
    return deploy_target


def get_clove_deploy_mode(context):
    """
    this function judge whether OnlyCloveStorage,
    if os or k8s exist in service, ceph need nginx, so not need tecsclinet
    else need tecsclient
    """
    ceph_deploy_info = {
        'deploy_mode': '',
        'is_need_tecsclient': False,
        'server_set': []}
    global_cfg = global_config_get(context)
    service_set = global_cfg.get('service_set', [])
    if 'os' not in service_set and 'ceph' in service_set:
        ceph_deploy_info['deploy_mode'] = 'CloveStorage'
    if not set(['os']).intersection(set(service_set)) and \
            'ceph' in service_set:
        ceph_deploy_info['is_need_tecsclient'] = True
    ceph_deploy_info['server_set'] = service_set
    LOG.info('ceph_deploy_info %s' % ceph_deploy_info)
    return ceph_deploy_info


def get_default_networks(context, values):
    default_networks = []
    if values['type'] == 'CloveStorage':
        default_networks = [
            'MANAGEMENT', 'STORAGE_DATA', 'STORAGE_CLUSTER']
        clove_deploy_mode = get_clove_deploy_mode(context)
        if clove_deploy_mode.get('is_need_tecsclient'):
            default_networks.append('TECSClient')
    elif values['type'] == 'TECS':
        default_networks = [
            'MANAGEMENT', 'TECSClient', 'DATAPLANE',
            'DEPLOYMENT', 'OUTBAND', 'PUBLICAPI']
    return default_networks


def global_config_update(context, global_config_id, values):
    """
    Set the given properties on an global_config and update it.

    :raises NotFound if global_config does not exist.
    """
    return _global_config_update(context, values, global_config_id)


def global_config_add(context, values):
    """Add an global_config from the values dictionary."""
    global_config = global_config_get(context)
    if global_config:
        global_config_id = global_config['id']
        return _global_config_update(context, values, global_config_id)
    else:
        return _global_config_update(context, values, None)


@retry
def global_config_get(context, global_config_id=None, session=None):
    """Get an global_config or raise if it does not exist."""
    session = session or get_session()
    global_config = {}
    if global_config_id:
        try:
            query = session.query(models.GlobalConfig).filter_by(
                id=global_config_id).filter_by(deleted=False)
            global_config_ref = query.one()
            global_config = global_config_ref.to_dict()
        except sa_orm.exc.NoResultFound:
            msg = "No global_config found with ID %s" % global_config_id
            LOG.error(msg)
            raise exception.NotFound(msg)
    else:
        query = session.query(models.GlobalConfig).filter_by(deleted=False)
        global_config_ref = query.first()

        if global_config_ref:
            global_config = global_config_ref.to_dict()
    if global_config.get('service_set'):
        global_config['service_set'] = global_config['service_set'].split(',')
    return global_config


@retry
@utils.no_4byte_params
def _global_config_update(context, values, global_config_id):
    session = get_session()
    if 'service_set' in values:
        values['service_set'] = ','.join(values['service_set'])
    with session.begin():
        if global_config_id:
            _drop_protected_attrs(models.GlobalConfig, values)
            values['updated_at'] = timeutils.utcnow()
            query = session.query(models.GlobalConfig).filter_by(
                id=global_config_id).filter_by(deleted=False)

            updated = query.update(values, synchronize_session='fetch')

            if not updated:
                msg = 'update global_config_id %s failed' % global_config_id
                raise exception.Conflict(msg)

        else:
            global_config_ref = models.GlobalConfig()
            global_config_ref.update(values)
            _update_values(global_config_ref, values)
            try:
                global_config_ref.save(session=session)
                global_config_id = global_config_ref.id
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate(
                    "global_config ID %s already exists!" % values['id'])

    return global_config_get(context, global_config_id)


@retry
def global_config_delete(context, global_config_id):
    """Destroy the global_config or raise if it does not exist."""
    session = get_session()
    with session.begin():
        global_config_ref = global_config_get(
            context, global_config_id, session)
        query = session.query(models.GlobalConfig).filter_by(
            id=global_config_id).filter_by(deleted=False)
        query.delete(synchronize_session='fetch')
    return global_config_ref


def get_cluster_config_value(cluster_id, key, default=None):
    return get_cluster_config(None, cluster_id, [key]).get(key, default)


@retry
def get_cluster_config(context, cluster_id, keys=None):
    session = get_session()
    if isinstance(keys, six.string_types):
        keys = keys.split(',')
    elif isinstance(keys, (list, set)):
        keys = keys
    else:
        keys = []
    cluster_config_refs = session.query(models.ClusterConfig).filter_by(
        deleted=False).filter_by(cluster_id=cluster_id)
    if keys:
        cluster_config_refs = cluster_config_refs.filter(
            models.ClusterConfig.key.in_(keys)).all()
    else:
        cluster_config_refs = cluster_config_refs.all()
    cluster_config_meta = {}
    for ref in cluster_config_refs:
        cluster_config_meta[ref.key] = ref.value
    return cluster_config_meta


def update_cluster_config_value(cluster_id, key, value):
    update_cluster_config(None, cluster_id, {key: value})


@retry
def update_cluster_config(context, cluster_id, config_meta):
    session = get_session()
    with session.begin():
        cluster_config_refs = session.query(models.ClusterConfig).filter_by(
            deleted=False).filter_by(cluster_id=cluster_id).all()

        update_keys = []
        for ref in cluster_config_refs:
            if ref.key in config_meta:
                ref.value = config_meta[ref.key]
                ref.updated_at = timeutils.utcnow()
                ref.save(session=session)
                update_keys.append(ref.key)
        for k, v in config_meta.items():
            if k in update_keys:
                continue
            cluster_config_ref = models.ClusterConfig()
            cluster_config_ref.key = k
            cluster_config_ref.value = v
            cluster_config_ref.cluster_id = cluster_id
            cluster_config_ref.save(session=session)


@retry
def del_cluster_config(context, cluster_id, key=None):
    session = get_session()
    cluster_configs = session.query(models.ClusterConfig).filter_by(
        deleted=False).filter_by(cluster_id=cluster_id)
    if key:
        cluster_configs = cluster_configs.filter_by(key=key)
    for ref in cluster_configs.all():
        ref.delete(session=session)


@retry
def get_host_interfaces(host_id=None, interface_id=None,
                        interface_name=None, session=None):
    try:
        # interface_host_ids = {}
        session = session or get_session()
        filter = {'deleted': False}
        if interface_id:
            filter.update({'id': interface_id})
        if host_id:
            filter.update({'host_id': host_id})
        if interface_name:
            filter.update({'name': interface_name})
        query = session.query(models.HostInterface).filter_by(**filter)
        host_interfaces_ref = query.all()
    except sa_orm.exc.NoResultFound:
        msg = "No host interface found by filter %s" % filter
        LOG.debug(msg)
        raise exception.NotFound(msg)
    return host_interfaces_ref


@retry
def update_used_ips_to_ip_ranges(context, ips_list, network_id, session=None):
    session = session or get_session()
    ip_range_values = {}
    filter = {'deleted': False, 'network_id': network_id}
    query = session.query(models.IpRange).filter_by(**filter)
    if query:
        ip_range_values['used_ips'] = ips_list
        ip_range_values['updated_at'] = timeutils.utcnow()
        query.update(ip_range_values,
                     synchronize_session='fetch')


@retry
def _column_networks_get(context, columns,
                         filters=None, session=None):
    session = session or get_session()
    filters = filters or {}
    support_extra_columns = {'ip_ranges', 'clusters'}
    columns.extend(['id', 'name', 'network_type', 'type', 'vlan_id'])
    columns_set = set(columns)
    extra_columns = columns_set & support_extra_columns
    columns = columns_set - support_extra_columns
    networks_id = None
    networks_type = None
    if 'networks_id' in filters:
        networks_id = filters.pop('networks_id')
    if 'networks_type' in filters:
        networks_type = filters.pop('networks_type')
    cluster_id = ''
    filter_network_ids = []
    if 'cluster_id' in filters:
        cluster_id = filters.pop('cluster_id')
        network_filter = [models.ClusterNetwork.deleted == undeleted_flag,
                          models.ClusterNetwork.cluster_id == cluster_id]
        query = session.query(models.ClusterNetwork.network_id).filter(
            sa_sql.and_(*network_filter))
        query_network_ids = query.all()
        for network_id in query_network_ids:
            filter_network_ids.append(
                getattr(network_id, 'network_id', ''))
    column_list = []
    for column in columns:
        column_list.append(getattr(models.Network, column))
    query = session.query(*column_list).filter_by(deleted=False)
    if cluster_id:
        query = query.filter(models.Network.id.in_(filter_network_ids))
    if networks_id:
        query = query.filter(models.Network.id.in_(networks_id))
    if networks_type:
        query = query.filter(models.Network.network_type.in_(networks_type))
    if filters:
        query = query.filter_by(**filters)
    networks = query.all()

    networks_data = []
    for network in networks:
        if 'name' in filters and filters['name'] != network.name:
            continue
        if getattr(network, 'type', '') == 'template':
            continue
        network_dict = {}
        for key in columns:
            network_dict[key] = getattr(network, key, '')
        if 'ip_ranges' in extra_columns:
            ip_ranges = get_network_ip_range(context, network_dict['id'])
            ip_range_list = config_ip_ranges(ip_ranges)
            network_dict['ip_ranges'] = ip_range_list
        if 'clusters' in extra_columns:
            clusters = get_network_cluster(context, network_dict['id'])
            network_dict['clusters'] = clusters
        networks_data.append(network_dict)
    return networks_data


def column_networks_get(context, columns, networks_id=None,
                        filters=None):
    """
    column可选字段为ip_ranges,clusters加上networks表的全部�?
    filters可过滤字段为cluster_id加上networks的全部列,
    例如,column = ['ip_ranges', 'id', 'name']
        filters = {'cluster_id': '123456',
                   'name': 'TECSClient',
                   'networks_type': ['PUBLICAPI', 'TECSClient']}
    """
    if filters:
        filters['networks_id'] = networks_id
    else:
        filters = {'networks_id': networks_id}
    return _column_networks_get(context, columns, filters)


def _clean_update_enhanced_config(ref, values):
    default_values = {
        "hugepages_config": {},
        "node_hugepages_config": {},
        "memory_reserved": 0,
        "node_memory_reserved": {},
        "allocated_cpus": [],
        "isolcpus": [],
        "component_configs": {},
        "other_kernel_configs": {}
    }
    for k, v in default_values.items():
        if k in values:
            setattr(ref, k, values[k])
        else:
            setattr(ref, k, default_values[k])


@retry
def update_compute_enhanced_configs(context, meta, session=None):
    """
    meta = [
        {"host_id": "host1", "target_name": "all", "hugepages_config": {}},
        {"host_id": "host2", "target_name": "all", "hugepages_config": {}}
    ]
    """
    update_meta = {}
    hosts_id = []
    exsited_metas = []
    for m in meta:
        if not m.get("host_id") or not m.get("target_name"):
            continue
        k = m["host_id"] + "," + m["target_name"]
        update_meta[k] = m
        hosts_id.append(m["host_id"])
    session = session or get_session()
    with session.begin():
        query = session.query(models.ComputeEnhancedConfig).filter(
            models.ComputeEnhancedConfig.host_id.in_(hosts_id)).\
            filter_by(deleted=False)
        for ref in query.all():
            k = ref.host_id + "," + ref.target_name
            if k not in update_meta.keys():
                continue
            exsited_metas.append(k)
            _clean_update_enhanced_config(ref, update_meta[k])
            ref.save(session=session)
        for k, m in update_meta.items():
            if k in exsited_metas:
                continue
            ref = models.ComputeEnhancedConfig()
            _update_values(ref, m)
            ref.save(session=session)


@retry
def update_compute_enhanced_config(context, meta, session=None):
    """
    meta = {"host_id": "host1", "target_name": "all", "hugepages_config": {}}
    """
    if not meta.get("host_id") or not meta.get("target_name"):
        msg = "host_id or target_name is empty:%s" % meta
        raise exception.Invalid(msg)
    session = session or get_session()
    with session.begin():
        ref = session.query(models.ComputeEnhancedConfig).\
            filter(
            models.ComputeEnhancedConfig.host_id ==
            meta["host_id"]).\
            filter(
            models.ComputeEnhancedConfig.target_name ==
            meta["target_name"]).\
            filter_by(deleted=False).first()
        if ref:
            _clean_update_enhanced_config(ref, meta)
        else:
            ref = models.ComputeEnhancedConfig()
            _update_values(ref, meta)
        ref.save(session=session)


@retry
def delete_compute_enhanced_configs(context, id_list, session=None):
    session = session or get_session()
    with session.begin():
        refs = session.query(models.ComputeEnhancedConfig).filter(
            models.ComputeEnhancedConfig.id.in_(id_list)).\
            filter_by(deleted=False).all()
        for ref in refs:
            ref.deleted = True
            ref.save(session=session)


def delete_compute_enhanced_config(context, id):
    return delete_compute_enhanced_configs(context, [id])


def add_compute_enhanced_config(context, meta):
    return update_compute_enhanced_config(context, meta)


def add_compute_enhanced_configs(context, meta):
    return update_compute_enhanced_configs(context, meta)


@retry
def list_compute_enhanced_configs(context, hosts_id=None, target_names=None):
    """
    hosts_id = [host1, host2, ...]
    target_names = ["all", "dvs", ...]
    """
    session = get_session()
    query = session.query(models.ComputeEnhancedConfig).\
        filter_by(deleted=False)
    if hosts_id:
        query = query.filter(
            models.ComputeEnhancedConfig.host_id.in_(hosts_id))
    if target_names:
        query = query.filter(
            models.ComputeEnhancedConfig.target_name.in_(target_names))
    res = []
    for ref in query.all():
        tmp_ref = ref.to_dict()
        tmp_ref.pop("updated_at") if "updated_at" in tmp_ref else None
        tmp_ref.pop("deleted_at") if "deleted_at" in tmp_ref else None
        tmp_ref.pop("created_at") if "created_at" in tmp_ref else None
        res.append(tmp_ref)
    return res


@retry
def list_compute_enhanced_config(context, host_id, target_names=None):
    """
    hosts_id = [host1, host2, ...]
    target_names = ["all", "dvs", ...]
    """
    session = get_session()
    query = session.query(models.ComputeEnhancedConfig).\
        filter_by(deleted=False).filter_by(host_id=host_id)
    res = {}
    if target_names:
        query = query.filter(
            models.ComputeEnhancedConfig.target_name.in_(target_names))
    for ref in query.all():
        tmp_ref = ref.to_dict()
        tmp_ref.pop("updated_at") if "updated_at" in tmp_ref else None
        tmp_ref.pop("deleted_at") if "deleted_at" in tmp_ref else None
        tmp_ref.pop("created_at") if "created_at" in tmp_ref else None
        res[ref.target_name] = tmp_ref
    return res


def list_compute_enhanced_config_all(context, host_id):
    res = list_compute_enhanced_config(
        context, host_id, target_names=["all"])
    return res.get("all", {})


def list_computes_enhanced_config_all(context, hosts_id=None):
    configs = list_compute_enhanced_configs(
        context, hosts_id)
    res = {}
    for config in configs:
        host_id = config['host_id']
        target_name = config['target_name']
        if host_id not in res:
            res[host_id] = {}
        res[host_id][target_name] = config
    return res


def _filter_out_enhanced_params(values):
    invalid_keys = []
    for k in Enhanced_Filter_Params:
        if k in values:
            invalid_keys.append(k)
    for k in invalid_keys:
        values.pop(k)


def _filter_enhanced_params(values):
    invalid_keys = []
    for k in values:
        if k not in Enhanced_Filter_Params:
            invalid_keys.append(k)
    for k in invalid_keys:
        values.pop(k)


@retry
def sync_enhanced_confings(context, host_id,
                           host_detail, session=None):
    hugepagesize = host_detail.get("hugepagesize")
    hugepagesize = hugepagesize or "1G"
    hugepages = host_detail.get("hugepages")
    hugepagesz_2M = host_detail.get("hugepagesz_2M")
    if not hugepagesz_2M and \
            not hugepages:
        return
    session = session or get_session()
    host_all_enhanced_config = \
        session.query(models.ComputeEnhancedConfig). \
        filter_by(host_id=host_id).filter_by(target_name="all"). \
        filter_by(deleted=False).first()
    if host_all_enhanced_config:
        hugepages_config = {}
        tmp_hugepages_config = \
            host_all_enhanced_config.hugepages_config or {}
        need_update = False
        if hugepages:
            hugepages_config[hugepagesize] = int(hugepages)
            if tmp_hugepages_config.get(hugepagesize, 0) != \
                    int(hugepages):
                need_update = True
        if hugepagesz_2M:
            hugepages_config["2M"] = int(hugepagesz_2M)
            if tmp_hugepages_config.get("2M", 0) != \
                    int(hugepagesz_2M):
                need_update = True
        if not need_update:
            return
        for k, v in tmp_hugepages_config.items():
            if k in hugepages_config.keys():
                continue
            hugepages_config[k] = v
        host_all_enhanced_config.hugepages_config = \
            hugepages_config
        host_all_enhanced_config.save(session=session)
    else:
        hugepages_config = {}
        if hugepages:
            hugepages_config[hugepagesize] = int(hugepages)
        if hugepagesz_2M:
            hugepages_config["2M"] = int(hugepagesz_2M)
        meta = {
            "host_id": host_id, "target_name": "all",
            "hugepages_config": hugepages_config
        }
        new_ref = models.ComputeEnhancedConfig()
        _update_values(new_ref, meta)
        new_ref.save(session=session)


@retry
def _update_hosts_enhanced_params(host_id, host_conf):
    session = get_session()
    with session.begin():
        _filter_enhanced_params(host_conf)
        host_conf['updated_at'] = timeutils.utcnow()
        host_ref = session.query(models.Host).filter_by(
            id=host_id).filter_by(deleted=False).first()
        if host_ref:
            host_ref.update(host_conf)
            host_ref.save(session=session)


def update_compute_enhanced_configs_foreign_hosts(
        context, host_id, enhanced_confs, host_conf):
    update_compute_enhanced_configs(context, enhanced_confs)
    _update_hosts_enhanced_params(host_id, host_conf)


@retry
def get_dispatch_status(filters=None):
    session = get_session()
    with session.begin():
        filters = filters if filters else {}
        query = session.query(models.DispatchVersionStatus). \
            filter_by(**filters).filter_by(deleted=False)
        return query.all()


@retry
def get_cluster_configs(cluster_id):
    session = get_session()
    with session.begin():
        cluster_config_refs = session.query(models.ClusterConfig).filter_by(
            deleted=False).filter_by(cluster_id=cluster_id)
        return cluster_config_refs.all()


@retry
def get_discover_host(filters=None):
    session = get_session()
    with session.begin():
        filters = filters if filters else {}
        query = session.query(models.DiscoverHost). \
            filter_by(**filters).filter_by(deleted=False)
        return query.all()


@retry
def update_tasks_ing(context, session=None):
    session = session or get_session()
    with session.begin():
        query = session.query(models.TaskInfo).\
            filter_by(silence_status='processing').filter_by(deleted=False)
        task_refs = query.all()
        for task_ref in task_refs:
            task = get_task(context, task_ref.task_id)
            if task.get('type') == constant.PAAS_SILENCE_INSTALL:
                continue
            task_ref.update({"silence_status": "continued",
                             "updated_at": timeutils.utcnow()})
            task_ref.save(session=session)
        return task_refs


@retry
def get_calla_vip_mapped_interfaces(session=None):
    session = session or get_session()
    querys = session.query(models.IpRange).filter_by(
        deleted=False).all()
    # used_ips :  [{ip1: 'vip'}, {'ip3': 'calla_vip'}]
    networks = set()
    for item in querys:
        if item['used_ips']:
            tmp_used_ips = ast.literal_eval(item['used_ips'])
            for ip_info in tmp_used_ips:
                ip_addr = list(ip_info.keys())[0]
                if ip_info[ip_addr] in ["calla_vip"]:
                    networks.add(item.network_id)
    querys = session.query(models.AssignedNetworks).filter_by(
        deleted=False).all()
    interfaces_id = set()
    for item in querys:
        if item.network_id in networks:
            interfaces_id.add(item.interface_id)
    querys = session.query(models.HostInterface).filter_by(
        deleted=False).all()
    interfaces = set()
    for item in querys:
        if item.id in interfaces_id:
            interfaces.add(item.name)
    return list(interfaces)


def resource_zone_get(context, zone_id, session=None):
    zone_ref = _resource_zone_get(context, zone_id, session=session)
    zone_enhanced_confs = list_compute_enhanced_config(context, zone_id)
    zone_dict = zone_ref.to_dict()
    zone_dict["enhanced_configs"] = zone_enhanced_confs
    return zone_dict


@retry
def resource_zone_list(context, filters=None, session=None):
    filters = filters or {}
    session = session or get_session()
    query = session.query(models.ResourceZone).filter_by(deleted=False)
    if filters.get('type'):
        query.filter_by(type=filters['type'])
    resource_zone_list = query.all()
    return [zone.to_dict() for zone in resource_zone_list]


def resource_zone_add(context, values):
    return _resource_zone_update(context, None, values)


def resource_zone_update(context, zone_id, values):
    return _resource_zone_update(context, zone_id, values)


@retry
def resource_zone_delete(context, zone_id):
    session = get_session()
    with session.begin():
        host_resource_zone_delete(context, zone_id=zone_id)
        zone_ref = _resource_zone_get(context, zone_id, session=session)
        zone_ref.delete(session=session)
    return zone_ref


@retry
def _resource_zone_get(context, zone_id, session=None):
    session = session or get_session()
    try:
        query = session.query(models.ResourceZone).filter_by(
            id=zone_id).filter_by(deleted=False)
        zone_ref = query.one()
    except sa_orm.exc.NoResultFound:
        msg = "No resource zone found with ID %s" % zone_id
        LOG.error(msg)
        raise exception.NotFound(msg)
    return zone_ref


@retry
def _resource_zone_update(context, zone_id, zone_values):
    values = zone_values.copy()
    _drop_protected_attrs(models.ResourceZone, values)
    session = get_session()
    with session.begin():
        if zone_id:
            zone_ref = _resource_zone_get(context, zone_id, session=session)
            values['updated_at'] = timeutils.utcnow()
        else:
            zone_ref = models.ResourceZone()
        zone_ref.update(values)
        zone_ref.save(session=session)
    return zone_ref


@retry
def _host_resource_zone_get(context, host_id=None, zone_id=None, session=None):
    session = session or get_session()
    query = session.query(models.HostResourceZone).filter_by(
        deleted=False)
    if host_id:
        query = query.filter_by(host_id=host_id)
    if zone_id:
        query = query.filter_by(resource_zone_id=zone_id)
    host_resource_zone = query.all()
    return host_resource_zone


def host_resource_zone_get(context, host_id=None, zone_id=None, session=None):
    host_resource_zone = _host_resource_zone_get(
        context, host_id=host_id, zone_id=zone_id, session=session)
    return [item.to_dict() for item in host_resource_zone]


@retry
def host_resource_zone_add(context, host_id, zone_id):
    if not host_id or not zone_id:
        msg = 'invalid host_id %s or zone_id %s' % (host_id, zone_id)
        LOG.error(msg)
        raise exception.Forbidden(msg)
    session = get_session()
    host_get(context, host_id, session=session)
    resource_zone_get(context, zone_id, session=session)
    host_resource_zone = _host_resource_zone_get(context, host_id, zone_id,
                                                 session=session)
    if not host_resource_zone:
        with session.begin():
            host_rz_ref = models.HostResourceZone()
            host_rz_ref.resource_zone_id = zone_id
            host_rz_ref.host_id = host_id
            host_rz_ref.save(session=session)
            return host_rz_ref
    return host_resource_zone[0]


@retry
def host_resource_zone_delete(context, host_id=None, zone_id=None):
    session = get_session()
    query = session.query(models.HostResourceZone).filter_by(
        deleted=False)
    if host_id:
        query = query.filter_by(host_id=host_id)
    if zone_id:
        query = query.filter_by(resource_zone_id=zone_id)
    host_resource_zone = query.all()
    if host_resource_zone:
        with session.begin():
            for host_rz in host_resource_zone:
                host_rz.delete(session=session)


def _update_hwinfo_change(session):
    query = session.query(models.GlobalConfig).filter_by(deleted=False)
    global_config_ref = query.first()
    if global_config_ref:
        counter = global_config_ref.to_dict().get('hwinfo_change_counter', 0)
        if counter >= 2147483647:
            counter = 0
        else:
            counter += 1
        global_config_ref.update({'hwinfo_change_counter': counter})


@retry
def update_hwinfo_change(context, session=None):
    if session:
        _update_hwinfo_change(session)
    else:
        session = get_session()
        with session.begin():
            _update_hwinfo_change(session)


def get_resource_zone_by_host_id(context, host_id):
    host_resource_zones = host_resource_zone_get(context, host_id)
    resource_zone = {}
    if host_resource_zones:
        resource_zone_id = host_resource_zones[0].get('resource_zone_id', '')
        resource_zone = resource_zone_get(context, resource_zone_id)
    return resource_zone


def update_resource_zone_by_host_id(context, host_id, values):
    host_resource_zones = host_resource_zone_get(context, host_id)
    resource_zone_id = host_resource_zones[0].get('resource_zone_id', '')
    return resource_zone_update(context, resource_zone_id, values)


@retry
def get_overlay_params_from_global_config(session=None):
    session = session or get_session()
    query = session.query(models.GlobalConfig).filter_by(
        deleted=False).first()
    config_items = query.config_items
    infranw_mode = config_items.get('infranw_mode', 'underlay')
    is_external_slb = config_items.get('is_external_slb', 'true')
    return infranw_mode, is_external_slb


@retry
def get_sort_host_version_patch_v2(
        context, host_id, target_name, file_type="", session=None):
    session = session or get_session()
    version_filter = [
        models.Targets.deleted == undeleted_flag,
        models.HostVersions.deleted == undeleted_flag,
        models.Version.deleted == undeleted_flag,
        models.Host.deleted == undeleted_flag,
        models.Host.id == models.HostVersions.host_id,
        models.Targets.name == target_name,
        models.Targets.id == models.Version.target_id,
        models.HostVersions.version_id == models.Version.id,
        models.Host.id == host_id
    ]
    query = session.query(models.HostVersions, models.Version).\
        filter(sa_sql.and_(*version_filter))
    if file_type:
        query = query.filter(models.Version.type == file_type)

    host_versions, host_patches = [], []
    for ref in query.all():
        host_version = {
            "id": ref.HostVersions.id,
            "version_id": ref.HostVersions.version_id,
            "patch_id": ref.HostVersions.patch_id,
            "version_name": ref.Version.name,
            "type": ref.Version.type
        }
        if ref.HostVersions.patch_id:
            patch = _version_patch_get(context, ref.HostVersions.patch_id)
            host_version["patch_name"] = patch.name
            host_patches.append(host_version)
        else:
            host_versions.append(host_version)
    if host_versions and len(host_versions) != 1:
        msg = "There must be one and only one host version member, " \
              "but %s found with target: %s, host_id: %s: , file_type: %s," \
              "Data is:\n%s" % (len(host_versions), target_name,
                                host_id, file_type, host_versions)
        LOG.error(msg)
        raise exception.Invalid(msg)
    return host_versions, host_patches


@retry
def delete_host_versions(context, host_id, version_id, session=None):
    session = session or get_session()
    try:
        query = session.query(models.HostVersions).filter_by(
            host_id=host_id).filter_by(version_id=version_id).filter_by(
            deleted=False)
        versions = query.all()
        for version in versions:
            version.delete(session=session)
    except sa_orm.exc.NoResultFound:
        msg = "No version found with ID %s" % version_id
        LOG.debug(msg)
        raise exception.NotFound(msg)


@retry
def get_vm_backup_info(host_id):
    session = get_session()
    query_ref = session.query(models.VmBackup).filter_by(
        host_id=host_id).filter_by(deleted=False).first()
    return query_ref.to_dict() if query_ref else {}


def system_config_update(context, id, values):
    """
    Set the given properties on an system config and update it.

    :raises NotFound if system config does not exist.
    """
    return _system_config_update(context, values, id)


def system_config_add(context, values):
    """Add an system_config from the values dictionary.
    values {'name': 'mode', config: {}}
    """
    cfgs = system_config_get(context, name=values.get('name'))
    if cfgs:
        return _system_config_update(context, values, cfgs[0].get('id'))
    else:
        return _system_config_update(context, values, None)


@retry
def get_discover_hosts_by_ip(context, ip):
    session = get_session()
    try:
        query = session.query(models.DiscoverHost).filter_by(
            ip=ip).filter_by(deleted=False)
        discover_host_info = query.all()
    except sa_orm.exc.NoResultFound:
        msg = "No discover_host found with IP %s" % ip
        LOG.debug(msg)
        raise exception.NotFound(msg)
    if discover_host_info:
        return discover_host_info[0].to_dict()
    return None


@retry
def column_hosts_interfaces_get(context, column, filters=None):
    filters = copy.deepcopy(filters) if filters else {}
    session = get_session()  # noqa
    support_extra_columns = {'host_interface_ips'}
    column_all = column.split(',')
    columns = []
    columns.extend(['id', 'name'])
    extra_columns = []
    for col in column_all:
        col = col.strip()
        if col in support_extra_columns:
            extra_columns.append(col)
            continue
        columns.append(col)
    query_columns = []
    for col in columns:
        query_columns.append(getattr(models.HostInterface, col))
    query = session.query(*query_columns)
    query = query.filter_by(deleted=False)
    if 'host_id' in filters:
        host_id = filters.pop('host_id')
        query = query.filter_by(host_id=host_id)
    if 'ip' in filters:
        ip = filters.pop('ip')
        query = query.filter_by(ip=ip)
    if 'mac' in filters:
        mac = filters.pop('mac')
        query = query.filter_by(mac=mac)
    if 'pci' in filters:
        pci = filters.pop('pci')
        query = query.filter_by(pci=pci)
    if not filters.get('is_vf'):
        query = query.filter_by(is_vf=False)
    host_interface_values = []
    for interface in query.all():
        host_interface = {}
        index = 0
        for value in interface:
            host_interface[columns[index]] = value
            index = index + 1
        if 'host_interface_ips' in extra_columns:
            host_interface_ips = get_host_interface_ips(
                context, host_interface['id'])
            host_interface['host_interface_ips'] = host_interface_ips
        host_interface_values.append(host_interface)
    return host_interface_values


@retry
def system_config_get(context, id=None, name=None, session=None):
    """Get an system config"""
    session = session or get_session()
    filter = {'deleted': False}
    if id:
        filter['id'] = id
    if name:
        filter['name'] = name
    try:
        query = session.query(models.SystemConfig).filter_by(**filter)
        system_configs = query.all()
    except sa_orm.exc.NoResultFound:
        msg = "No system config found"
        LOG.error(msg)
        raise exception.NotFound(msg)
    return [system_config.to_dict() for system_config in system_configs]


@retry
@utils.no_4byte_params
def _system_config_update(context, values, id):
    session = get_session()
    with session.begin():
        if id:
            _drop_protected_attrs(models.SystemConfig, values)
            values['updated_at'] = timeutils.utcnow()
            query = session.query(models.SystemConfig).filter_by(
                id=id).filter_by(deleted=False)
            updated = query.update(values, synchronize_session='fetch')

            if not updated:
                msg = 'update system config %s failed' % id
                raise exception.Conflict(msg)
        else:
            system_model_ref = models.SystemConfig()
            system_model_ref.update(values)
            _update_values(system_model_ref, values)
            try:
                system_model_ref.save(session=session)
                id = system_model_ref.id
            except db_exception.DBDuplicateEntry:
                raise exception.Duplicate(
                    "system config ID %s already exists!" % values['id'])
    return system_config_get(context, id)


def _check_id(id, model_obj):
    """
    Author: Tan.linfeng Date: May,19,2022 created
    Details: check if the given id is valid before executing operations.
    """
    if (id and len(id) > model_obj.id.property.columns[0].type.length):
        raise exception.NotFound()


@retry
def _plugin_get(context, plugin_id=None, session=None,
                force_show_deleted=False):
    """
    Author: Tan.linfeng Date: May,19,2022 created
    Details: Get plugin info from db
    """
    _check_id(plugin_id, models.Plugins)
    session = session or get_session()
    try:
        if plugin_id is not None:
            query = session.query(models.Plugins).filter_by(
                id=plugin_id).filter_by(deleted=False)
        else:
            query = session.query(models.Plugins).filter_by(deleted=False)
        # filter out deleted items if context disallows it
        if not force_show_deleted and not context.can_see_deleted:
            query = query.filter_by(deleted=False)

        if plugin_id is not None:
            plugin_info = query.one()
        else:
            plugin_info = query.all()
    except sa_orm.exc.NoResultFound:
        msg = "No plugin found with ID %s" % plugin_id
        LOG.debug(msg)
        raise exception.NotFound(msg)
    return plugin_info


@retry
def plugin_add(context, values):
    """
    Author: Tan.linfeng Date: May,19,2022 created
    Details: Add plugin info to db
    :param context: Request context
    :param values: A dict of attributes to set
    """
    values = values.copy()
    session = get_session()
    with session.begin():
        plugin_ref = models.Plugins()
        plugin_ref.update(values)
        _update_values(plugin_ref, values)
        try:
            plugin_ref.save(session=session)
        except db_exception.DBDuplicateEntry:
            raise exception.Duplicate("plugin ID %s already exists!" %
                                      values['id'])
        plugin_id = plugin_ref.id
        return _plugin_get(context, plugin_id=plugin_id, session=session)


def plugin_get(context, plugin_id):
    plugin_ref = _plugin_get(context, plugin_id)
    return plugin_ref


def plugin_list(context, **param):
    """
    Author: Tan.linfeng Date: May,19,2022 created
    Details: Get plugins from db
    :param filters: dict of filter keys and values. If a 'properties'
                    key is present, it is treated as a dict of key/value
                    filters on the host properties attribute
    :param marker: host id after which to start page
    :param limit: maximum number of hosts to return
    :param sort_key: list of host attributes by which results should be sorted
    :param sort_dir: directions in which results should be sorted (asc, desc)
    """
    plugin_ref = _plugin_get(context)
    return plugin_ref


@retry
def plugin_destroy(context, plugin_id):
    """
    Author: Tan.linfeng Date: May,19,2022 created
    Details: Delete plugin from db
    """
    session = get_session()
    with session.begin():
        plugin_ref = _plugin_get(context, plugin_id, session=session)
        plugin_ref.delete(session=session)
        return plugin_ref


@retry
def versions_destroy_with_target_id(context, target_id, session=None):
    session = session or get_session()
    versions_info = session.query(models.Version).filter_by(
        deleted=False, target_id=target_id).all()
    for version_info in versions_info:
        host_patch_history_list = \
            session.query(models.HostPatchHistory).filter_by(
                deleted=False, version_id=version_info['id']).all()
        for path_hostory_ref in host_patch_history_list:
            path_hostory_ref.delete(session=session)
        host_version_history_list = \
            session.query(models.HostVersionHistory).filter_by(
                deleted=False, version_id=version_info['id']).all()
        for version_history_ref in host_version_history_list:
            version_history_ref.delete(session=session)
        host_version_list = session.query(models.HostVersions).filter_by(
            deleted=False, version_id=version_info['id']).all()
        for host_version_ref in host_version_list:
            host_version_ref.delete(session=session)
        dispatch_status_list = \
            session.query(models.DispatchVersionStatus).filter_by(
                deleted=False, version_id=version_info['id']).all()
        for status_ref in dispatch_status_list:
            status_ref.delete(session=session)
        version_patch_filter = {'version_id': version_info['id']}
        delete_host_version_patchs_member(context, version_patch_filter)
        version_destroy(context, version_info.id, session=session)
    version_config_list = session.query(models.VersionConfig).filter_by(
        deleted=False, target_id=target_id).all()
    for version_config_ref in version_config_list:
        version_config_ref.delete(session=session)


@retry
def target_and_version_destroy_with_target_id(context, target_id):
    session = get_session()
    del_target_status([target_id], session=session)
    target_infos = target_get(context, id=target_id, session=session)
    delete_target_data(context, target_infos[0]['name'], session=session)
    versions_destroy_with_target_id(context, target_id, session=session)
    taregt_list = session.query(models.Targets).filter_by(
        deleted=False, id=target_id).all()
    for taregt_ref in taregt_list:
        taregt_ref.delete(session=session)


@retry
@utils.no_4byte_params
def add_target_status(context, target_name, description, host_id):
    """
    add to target and targetStatus.
    """
    session = get_session()
    with session.begin():
        targets = session.query(models.Targets).filter_by(
            name=target_name).filter_by(deleted=False).all()
        if not targets:
            target = models.Targets()
            target.name = target_name
            target.description = description
            target.save(session=session)
        else:
            target = targets[0]

        target_status = session.query(models.TargetStatus).filter_by(
            host_id=host_id).filter_by(target_id=target.id).\
            filter_by(deleted=False).all()
        if not target_status:
            target_status_ref = models.TargetStatus()
            target_status_ref.host_id = host_id
            target_status_ref.target_id = target.id
            target_status_ref.save(session=session)


@retry
def get_host_networks_by_id(host_id):
    networks_filter = [
        models.Host.id == host_id,
        models.HostInterface.host_id == models.Host.id,
        models.HostInterface.id == models.AssignedNetworks.interface_id,
        models.Network.id == models.AssignedNetworks.network_id,
        models.HostInterface.deleted == undeleted_flag,
        models.AssignedNetworks.deleted == undeleted_flag,
        models.Network.deleted == undeleted_flag,
    ]

    host_networks_detail = get_session().query(models.HostInterface.name,
                                               models.HostInterface.type,
                                               models.AssignedNetworks.ip,
                                               models.Network.name,
                                               models.Network.network_type,
                                               models.Network.ip_version).filter(
        sa_sql.and_(*networks_filter)).all()

    host_networks = []
    for host_network_detail in host_networks_detail:
        host_network = {}
        host_network['type'] = host_network_detail[4]
        host_network['name'] = host_network_detail[3]
        host_network['ip_version'] = host_network_detail[5]
        host_network['interfaces'] = []
        interface = {}
        interface['name'] = host_network_detail[0]
        interface['type'] = host_network_detail[1]
        interface['ip'] = host_network_detail[2]
        host_network['interfaces'].append(interface)
        host_networks.append(host_network)
    return host_networks


@retry
def get_host_versions(host_id):
    session = get_session()
    with session.begin():
        query = session.query(
            models.HostVersions, models.Version, models.Targets,
            models.VersionPatch).filter(
            and_(
                models.HostVersions.host_id == host_id,
                models.Version.id == models.HostVersions.version_id,
                models.Targets.id == models.Version.target_id,
                models.HostVersions.deleted == undeleted_flag,
                models.Version.deleted == undeleted_flag,
                models.Targets.deleted == undeleted_flag,
            )
        ).outerjoin(
                models.VersionPatch,
                models.VersionPatch.id == models.HostVersions.patch_id
        ).order_by(models.HostVersions.created_at.asc())
        host_versions = {}
        for host_version, version, target, patch in query.all():
            target_name = target.name
            if target_name == 'thirdpkg' and version.type != 'thirdpkg':
                target_name = f"{target.name}_{version.type}"
            hv = host_versions.setdefault(target_name, {})
            if not hv:
                hv.update({
                    'id': host_version.id,
                    'name': version.name,
                    'version_id': version.id,
                    'target': target_name,
                    'target_id': target.id,
                    'patches': [{'id': patch.id, 'name': patch.name}] if patch else [],
                })
                continue
            if patch:
                hv['patches'].append({'id': patch.id, 'name': patch.name})

        return list(host_versions.values())


@retry
def get_host_targets_status(host_id):
    session = get_session()
    with session.begin():
        query = session.query(
            models.TargetStatus, models.Targets).filter(
            and_(
                models.TargetStatus.host_id == host_id,
                models.TargetStatus.target_id == models.Targets.id,
                models.TargetStatus.deleted == undeleted_flag,
                models.Targets.deleted == undeleted_flag,
            )
        )
        host_targets_status = []
        for target_status, target in query.all():
            host_targets_status.append(
                {
                    'id': target_status.id,
                    'name': target.name,
                    'status': target_status.status,
                    'progress': target_status.progress,
                    'messages': target_status.messages,
                    'add_info': target_status.add_info
                }
            )

        return host_targets_status


def is_paas_in_engineering_mode(context):
    sys_configs = system_config_get(context)
    paas_system_mode = None
    for sys_cfg in sys_configs:
        if sys_cfg['name'] == "paas_system_mode":
            paas_system_mode = sys_cfg['config']
            break
    if not paas_system_mode:
        return True

    if paas_system_mode['target_mode'] != 'engineering':
        return False

    task_id = paas_system_mode["task_id"]
    if not task_id:
        return True
    task = task_get(context, task_id)
    return task['status'] == 'complete'


# Started by AICoder, pid:qe7eala596bafbc148970a1a20a486019d372f7e
@retry
def remove_host_from_clusters(host_id):
    session = get_session()
    with session.begin():
        session.query(models.ClusterHost).filter_by(
            host_id=host_id).filter_by(deleted=False).delete()
# Ended by AICoder, pid:qe7eala596bafbc148970a1a20a486019d372f7e


@retry
def copy_table_data(table_config: dict, source_host_id: str,
                    target_host_id: str) -> int | None:
    model_class = table_config['model']
    session = get_session()
    try:
        with session.begin():
            # 检查目标主机是否已有数据
            existing_count = session.query(model_class).filter_by(
                host_id=target_host_id, deleted=False).count()
            if existing_count > 0:
                # 目标主机已有该表数据，认为已执行过，直接返回
                return 0
            # 获取源主机的所有相关记录
            source_records = session.query(model_class).filter_by(
                host_id=source_host_id, deleted=False).all()
            for record in source_records:
                record_dict = record.to_dict()
                new_record = model_class()
                record_dict.pop('id', None)
                record_dict.pop('created_at', None)
                record_dict.pop('updated_at', None)
                record_dict['host_id'] = target_host_id

                new_record.update(record_dict)
                new_record.id = str(uuid.uuid4())
                new_record.created_at = datetime.datetime.now()
                new_record.updated_at = datetime.datetime.now()
                LOG.info(f"sync new host info: {new_record.to_dict()}")
                session.add(new_record)
    except Exception as e:
        LOG.error(f"copy {model_class.__tablename__} failed: {str(e)}")
        raise e
    return None


@retry
def sync_single_target_status(target_config, source_host_id, target_host_id):
    target_name = target_config['name']
    session = get_session()
    with session.begin():
        target = session.query(models.Targets).filter_by(name=target_name).first()
        if not target:
            LOG.warning(f"not found '{target_name}'")
            return
        target_id = target.id
        source_status = session.query(models.TargetStatus).filter_by(
            host_id=source_host_id,
            target_id=target_id
        ).first()

        if not source_status:
            LOG.info(f"not found '{target_name}' in '{source_host_id}'")
            return

        status_data = {
            'status': target_config.get('status', 'complete'),
            'progress': 100,
            'messages': '',
            'sub_status': '',
            'type': source_status.type
        }

        existing_status = session.query(models.TargetStatus).filter_by(
            host_id=target_host_id,
            target_id=target_id
        ).first()

        if existing_status:
            for key, value in status_data.items():
                setattr(existing_status, key, value)
        else:
            new_status = models.TargetStatus(
                host_id=target_host_id,
                target_id=target_id,
                **status_data
            )
            session.add(new_status)
        return
