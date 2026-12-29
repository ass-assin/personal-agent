# flake8: noqa

# Started by AICoder, pid:j24d2vcb7ef4da1147280a876501924b5fa55fe5
import os
import re
import pwd
import sys
import grp
import json
import shutil
import psutil
import logging
from configparser import ConfigParser
from typing import Any
from typing import Callable
from typing import List
import netaddr
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.engine.url import make_url

from daisy.common import cert_generator
from paas_lcm.common import aes

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s.%(msecs)03d %(name)s:%(lineno)d %(levelname)s %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)

LOG = logging.getLogger('confgen')

BASE_CONF = '/var/lib/configs/base.conf'
DAISY_API_CONF = '/etc/daisy/daisy-api.conf'
CALLA_API_CONF = '/etc/calla/calla-api.conf'
HORIZON_CONF = '/etc/horizon/horizon.conf'
LOCAL_SETTING = '/etc/openstack-dashboard/local_settings'
DAISYRC_ADMIN = '/root/daisyrc_admin'
DAISYRC_ADMIN_V2 = '/root/daisyrc_admin_v2'
DISCOVERD_CONF = '/etc/ironic-discoverd/discoverd.conf'
CEPH_DISCOVERD_CONF = '/etc/ironic-discoverd/discoverd_net_mgnt.conf'
DAISY_REGISTRY_CONF = '/etc/daisy/daisy-registry.conf'
DAISY_INSTALL_CONF = '/var/lib/daisy/daisy_install/daisy.conf'
RSYSLOG_CONF = '/etc/rsyslog.conf'
RSYSLOG_CONF_TEMPLATE = '/var/lib/daisy/scripts/rsyslog_template.conf'
LOG_AGENT_CONF = '/var/lib/daisy/scripts/fluent_bit.conf'
DAISY_UID = pwd.getpwnam('daisy').pw_uid
DAISY_GID = grp.getgrnam('daisy').gr_gid
FILE_MODE = 0o600


def __get_daisy_url(ip):
    daisy_url = f'https://{ip}:29292'
    if netaddr.IPAddress(ip).version == 6:
        daisy_url = f'https://[{ip}]:29292'
    return daisy_url


def is_launch_on_demand_enabled(session):
    if 'launch_on_demand' in os.environ:
        return os.environ['launch_on_demand'] == 'True'

    sys_config = session.execute(
        "select config from system_config where"
        " name='feature_gates';").fetchall()
    if not sys_config:
        return False
    features = json.loads(sys_config[0][0])
    return features.get('launch_on_demand', False)


def set_daisy_bind_host(session, daisy_api_conf, base_config):
    daisy_management_ip = base_config.get('DEFAULT', 'daisy_management_ip')
    internal_ip = daisy_management_ip
    hosts = session.execute(
        "select id,name,node_type from hosts where string_to_array(node_type, ',') "
        "&& array['PaaSController', 'caisson_node'];").fetchall()
    if len(hosts) == 1:
        LOG.info('daisy is single node, set host mgnt ip to '
                 'daisy bind host directly')
        bind_host = daisy_management_ip
    else:
        daisy_mgnt_vip = session.execute(
            "select vips.vip from vips join roles on vips.role_id=roles.id "
            "where roles.name='daisy';").fetchall()
        LOG.info(f'daisy vip is {daisy_mgnt_vip[0][0]}, set vip to '
                 'daisy bind host directly')
        bind_host = daisy_mgnt_vip[0][0]
        internal_ip = bind_host
    if is_launch_on_demand_enabled(session):
        if netaddr.IPAddress(daisy_management_ip).version == 4:
            LOG.info('launch on demand is enabled, '
                     'set local host to daisy bind host')
            bind_host = '127.0.0.1'
        else:
            bind_host = '::1'
    daisy_api_conf.set('DEFAULT', 'bind_host', bind_host)
    daisy_api_conf.set('DEFAULT', 'internal_ip', internal_ip)


def set_daisy_scenario(session, daisy_api_conf):
    tcf_scenario_id, is_new_fusionized_tcf = get_tcf_scenario(session)
    daisy_api_conf.set('DEFAULT', 'tcf_scenario_id', str(tcf_scenario_id))
    daisy_api_conf.set(
        'DEFAULT', 'is_new_fusionized_tcf', str(is_new_fusionized_tcf))


def get_tcf_scenario(session):
    tcf_scenario_id, config_items = session.execute(
        "select tcf_scenario_id, config_items from global_config;"
    ).fetchall()[0]
    config_items = json.loads(config_items)
    is_new_fusionized_tcf = config_items.get('is_new_fusionized_tcf', False)
    return tcf_scenario_id, is_new_fusionized_tcf


def set_daisy_keystone_conf(daisy_api_conf, base_config):
    keystone_password = base_config.get(
        'DEFAULT', 'keystone_password', fallback=None)
    if not keystone_password:
        return

    tcf_scenario_id = daisy_api_conf.get('DEFAULT', 'tcf_scenario_id')
    is_new_fusionized_tcf = daisy_api_conf.get(
        'DEFAULT', 'is_new_fusionized_tcf')
    if tcf_scenario_id == '6' and is_new_fusionized_tcf.lower() == 'false':
        project_name = 'services'
        identity_uri = 'https://internal-vip:5000'
        auth_url = 'https://internal-vip:5000/v3'
    else:
        project_name = 'admin'
        identity_uri = 'https://keystone-v1:5000'
        auth_url = 'https://keystone-v1:5000/v3'

    daisy_api_conf.set('paste_deploy', 'flavor', 'keystone')
    daisy_api_conf.set('keystone_authtoken', 'auth_url', auth_url)
    daisy_api_conf.set('keystone_authtoken', 'project_name', project_name)
    daisy_api_conf.set('keystone_authtoken', 'identity_uri', identity_uri)
    daisy_api_conf.set('keystone_authtoken', 'admin_tenant_name', project_name)
    daisy_api_conf.set('keystone_authtoken',
                       'admin_password', keystone_password)
    daisy_api_conf.set('keystone_authtoken', 'password', keystone_password)


def set_daisy_workers(session, daisy_api_conf):
    controller_hosts = session.execute(
        "select name from hosts where node_type like"
        " '%PaaSController%' and deleted='f' and mark_replace!=1;").fetchall()
    if len(controller_hosts) <= 3:
        daisy_api_conf.set('DEFAULT', 'workers', str(1))
        return
    cpu_count = psutil.cpu_count()
    memory_info = psutil.virtual_memory()
    total_memory = memory_info.total / (1024 ** 3)
    if cpu_count < 6 or total_memory < 30:
        workers = 1
    elif cpu_count >= 16:
        workers = 16
    else:
        workers = cpu_count
    daisy_api_conf.set('DEFAULT', 'workers', str(workers))


def set_calla_keystone_conf(daisy_api_conf, calla_api_conf):
    keystone_password = daisy_api_conf.get('DEFAULT', 'password')
    calla_api_conf.set('DEFAULT', 'password', keystone_password)

    if daisy_api_conf.get('paste_deploy', 'flavor',
                          fallback=None) != 'keystone':
        return

    calla_api_conf.set('paste_deploy', 'flavor', 'keystone')
    identity_uri = daisy_api_conf.get('keystone_authtoken', 'identity_uri')
    admin_pwd = daisy_api_conf.get('keystone_authtoken', 'admin_password')
    auth_url = daisy_api_conf.get('keystone_authtoken', 'auth_url')
    pwd = daisy_api_conf.get('keystone_authtoken', 'password')
    tenant = daisy_api_conf.get('keystone_authtoken', 'admin_tenant_name')
    project = daisy_api_conf.get('keystone_authtoken', 'project_name')

    calla_api_conf.set('keystone_authtoken', 'identity_uri', identity_uri)
    calla_api_conf.set('keystone_authtoken', 'admin_password', admin_pwd)
    calla_api_conf.set('keystone_authtoken', 'auth_url', auth_url)
    calla_api_conf.set('keystone_authtoken', 'password', pwd)
    calla_api_conf.set('keystone_authtoken', 'admin_tenant_name', tenant)
    calla_api_conf.set('keystone_authtoken', 'project_name', project)


def format_db_connection(db_connection):
    try:
        db_connection = aes.aes_decrypt(db_connection)
        url = make_url(db_connection)
        return str(url)
    except Exception as e:
        LOG.exception(f"Failed to parse DB connection URL: {e}, using fallback")
        raise


def gen_daisy_api_conf(config):
    daisy_api_conf = ConfigParser()
    daisy_api_conf.read(DAISY_API_CONF)
    try:
        keystone_password = config.get(
            'DEFAULT', 'keystone_password', fallback=None)
        daisy_api_conf.set('DEFAULT', 'password', keystone_password)

        daisy_db_connection = config.get(
            'DEFAULT', 'daisy_db_connection', fallback=None)
        if not daisy_db_connection:
            LOG.info('daisy db connection is empty, set host mgnt ip to '
                     'daisy bind host directly')
            daisy_management_ip = config.get('DEFAULT', 'daisy_management_ip')
            daisy_api_conf.set('DEFAULT', 'bind_host', daisy_management_ip)
            daisy_api_conf.set('DEFAULT', 'internal_ip', daisy_management_ip)
            return
        db_connection = format_db_connection(daisy_db_connection)
        daisy_api_conf.set('database', 'connection',
                           aes.aes_encrypt(db_connection))
        daisy_api_conf.remove_option('database', 'max_retries')
        daisy_api_conf.remove_option('database', 'retry_interval')
        engine = create_engine(aes.aes_decrypt(db_connection))
        with sessionmaker(bind=engine)() as session:
            set_daisy_bind_host(session, daisy_api_conf, config)
            set_daisy_scenario(session, daisy_api_conf)
            set_daisy_keystone_conf(daisy_api_conf, config)
            set_daisy_workers(session, daisy_api_conf)
    finally:
        with open(DAISY_API_CONF, 'w') as f:
            daisy_api_conf.write(f)
        os.chown(DAISY_API_CONF, DAISY_UID, DAISY_GID)
        os.chmod(DAISY_API_CONF, FILE_MODE)


def gen_daisy_registry_conf(config):
    daisy_api_conf = ConfigParser()
    daisy_api_conf.read(DAISY_API_CONF)
    daisy_registry_conf = ConfigParser()
    daisy_registry_conf.read(DAISY_REGISTRY_CONF)
    daisy_registry_conf.set('DEFAULT', 'bind_host', '127.0.0.1')
    daisy_registry_conf.set(
        'DEFAULT', 'workers', daisy_api_conf.get('DEFAULT', 'workers'))
    daisy_registry_conf.set(
        'database', 'connection', daisy_api_conf.get('database', 'connection'))
    daisy_registry_conf.remove_option('database', 'max_retries')
    daisy_registry_conf.remove_option('database', 'retry_interval')
    with open(DAISY_REGISTRY_CONF, 'w') as f:
        daisy_registry_conf.write(f)
    os.chown(DAISY_REGISTRY_CONF, DAISY_UID, DAISY_GID)
    os.chmod(DAISY_REGISTRY_CONF, FILE_MODE)


def gen_discoverd_conf(config):
    daisy_api_conf = ConfigParser()
    daisy_api_conf.read(DAISY_API_CONF)
    discoverd_conf = ConfigParser()
    discoverd_conf.read(DISCOVERD_CONF)
    internal_ip = daisy_api_conf.get('DEFAULT', 'internal_ip', fallback=None)
    discoverd_conf.set('discoverd', 'listen_address', internal_ip)
    discoverd_conf.set('discoverd', 'daisy_url', __get_daisy_url(internal_ip))
    with open(DISCOVERD_CONF, 'w') as f:
        discoverd_conf.write(f)
    os.chown(DISCOVERD_CONF, DAISY_UID, DAISY_GID)
    os.chmod(DISCOVERD_CONF, FILE_MODE)
    # ceph
    daisy_net_mgnt_vip = config.get(
        'DEFAULT', 'daisy_net_mgnt_vip', fallback=None)
    if not daisy_net_mgnt_vip:
        return
    ceph_discoverd_conf = ConfigParser()
    ceph_discoverd_conf.read(CEPH_DISCOVERD_CONF)
    ceph_discoverd_conf.set('discoverd', 'listen_address', daisy_net_mgnt_vip)
    with open(CEPH_DISCOVERD_CONF, 'w') as f:
        ceph_discoverd_conf.write(f)
    os.chown(CEPH_DISCOVERD_CONF, DAISY_UID, DAISY_GID)
    os.chmod(CEPH_DISCOVERD_CONF, FILE_MODE)


def gen_calla_api_conf(config):
    daisy_api_conf = ConfigParser()
    daisy_api_conf.read(DAISY_API_CONF)
    calla_api_conf = ConfigParser()
    calla_api_conf.read(CALLA_API_CONF)
    bind_host = daisy_api_conf.get('DEFAULT', 'bind_host')
    calla_api_conf.set('DEFAULT', 'bind_host', bind_host)
    calla_db = config.get('DEFAULT', 'calla_db_connection', fallback=None)
    if calla_db:
        calla_db = format_db_connection(calla_db)
        calla_api_conf.set('database', 'connection', aes.aes_encrypt(calla_db))
        calla_api_conf.remove_option('database', 'max_retries')
        calla_api_conf.remove_option('database', 'retry_interval')
    set_calla_keystone_conf(daisy_api_conf, calla_api_conf)
    with open(CALLA_API_CONF, 'w') as f:
        calla_api_conf.write(f)
    os.chown(CALLA_API_CONF, DAISY_UID, DAISY_GID)
    os.chmod(CALLA_API_CONF, FILE_MODE)


def gen_horizon_conf(config):
    daisy_api_conf = ConfigParser()
    daisy_api_conf.read(DAISY_API_CONF)
    horizon_conf = ConfigParser()
    uppercase_options = {'IDLE_TIMEOUT', 'MAX_TIMEOUT', 'MAX_SESSION'}
    horizon_conf.optionxform = lambda opt: opt if opt in uppercase_options else opt.lower()
    horizon_conf.read(HORIZON_CONF)

    bind_host = daisy_api_conf.get('DEFAULT', 'bind_host')
    if bind_host in ['127.0.0.1', '::1']:
        horizon_conf.set('DEFAULT', 'bind_host', '127.0.0.1')
    else:
        horizon_conf.set('DEFAULT', 'bind_host', bind_host)
    internal_ip = daisy_api_conf.get('DEFAULT', 'internal_ip')
    daisy_url = __get_daisy_url(internal_ip)
    horizon_conf.set('DEFAULT', 'DAISY_ENDPOINT_URL', daisy_url)
    horizon_conf.set('DEFAULT', 'CALLA_ADDR', internal_ip)
    if daisy_api_conf.get('paste_deploy', 'flavor',
                          fallback=None) == 'keystone':
        LOG.info('update local_settings keystone conf')
        auth_url = daisy_api_conf.get('keystone_authtoken', 'auth_url')
        horizon_conf.set('DEFAULT', 'OPENSTACK_KEYSTONE_URL', auth_url)
        horizon_conf.set('DEFAULT', 'TOGGLE_AUTH_TOKEN', "ON")
        if not horizon_conf.has_section('OPENSTACK_API_VERSIONS'):
            horizon_conf.add_section('OPENSTACK_API_VERSIONS')
        horizon_conf.set('OPENSTACK_API_VERSIONS', 'identity', "3")

    idle_timeout = config.get('DEFAULT', 'IDLE_TIMEOUT', fallback=None)
    max_timeout = config.get('DEFAULT', 'MAX_TIMEOUT', fallback=None)
    max_session = config.get('DEFAULT', 'MAX_SESSION', fallback=None)
    if idle_timeout:
        horizon_conf.set('DEFAULT', 'IDLE_TIMEOUT', idle_timeout)
        horizon_conf.set('DEFAULT', 'MAX_TIMEOUT', max_timeout)
        horizon_conf.set('DEFAULT', 'MAX_SESSION', max_session)
    with open(HORIZON_CONF, 'w') as f:
        horizon_conf.write(f)

    os.chown(HORIZON_CONF, DAISY_UID, DAISY_GID)
    os.chmod(HORIZON_CONF, FILE_MODE)


def gen_daisyrc_admin(config):
    daisy_api_conf = ConfigParser()
    daisy_api_conf.read(DAISY_API_CONF)
    internal_ip = daisy_api_conf.get('DEFAULT', 'internal_ip')
    daisy_url = __get_daisy_url(internal_ip)
    calla_url = daisy_url.replace('29292', '19393')
    is_ha_finished = daisy_api_conf.get('paste_deploy', 'flavor',
                                        fallback=None) == 'keystone'
    auth_url = daisy_api_conf.get(
        'keystone_authtoken', 'auth_url', fallback=None) if is_ha_finished \
        else ''
    _update_daisyrc_admin_file(DAISYRC_ADMIN, daisy_url, calla_url, auth_url)
    _update_daisyrc_admin_file(DAISYRC_ADMIN_V2, daisy_url,
                               calla_url, auth_url)


def _update_daisyrc_admin_file(file_path, daisy_url, calla_url, auth_url):
    with open(file_path, 'r+') as f:
        data = f.read()
        data = re.sub(r'^export OS_ENDPOINT=.*$',
                      f'export OS_ENDPOINT={daisy_url}',
                      data, flags=re.MULTILINE)
        data = re.sub(
            r'^export OS_CALLA_ENDPOINT=.*$',
            f'export OS_CALLA_ENDPOINT={calla_url}',
            data, flags=re.MULTILINE)
        data = re.sub(r'^export OS_AUTH_URL=.*$',
                      f'export OS_AUTH_URL={auth_url}',
                      data, flags=re.MULTILINE)
        f.seek(0)
        f.write(data)
        f.truncate()


def gen_daisy_install_conf(config):
    install_conf = ConfigParser()
    install_conf.read(DAISY_INSTALL_CONF)
    install_conf.set(
        'DEFAULT', 'daisy_management_ip',
        config.get('DEFAULT', 'daisy_management_ip'))
    with open(DAISY_INSTALL_CONF, 'w') as f:
        install_conf.write(f)
    os.chown(DAISY_INSTALL_CONF, DAISY_UID, DAISY_GID)
    os.chmod(DAISY_INSTALL_CONF, FILE_MODE)


def get_daisy_hosts_ip(daisy_db_connection):
    db_connection = format_db_connection(daisy_db_connection)
    engine = create_engine(aes.aes_decrypt(db_connection))
    with sessionmaker(bind=engine)() as session:
        q = f"select assigned_networks.ip from assigned_networks " \
            f"join networks on assigned_networks.network_id = networks.id " \
            f"join host_interfaces on " \
            f"assigned_networks.interface_id=host_interfaces.id " \
            f"join hosts on host_interfaces.host_id=hosts.id " \
            f"where hosts.node_type " \
            f"like '%caisson_node%' and hosts.deleted = 'f'" \
            f"and assigned_networks.deleted='f' " \
            f"and networks.is_default_stack = 1 " \
            f"and networks.network_type='MANAGEMENT' " \
            f"and networks.name!='net_mgmt';"
        ip_infos = session.execute(q).fetchall()
        if not ip_infos:
            raise Exception('get controller host managment ip info failed')
        controller_hosts_ip = [info[0] for info in ip_infos]
        LOG.info(f"get daisy host ips: {controller_hosts_ip}")
        return controller_hosts_ip


def modify_rsyslog_conf(controller_hosts_ip, daisy_management_ip, internal_ip):
    with open(RSYSLOG_CONF_TEMPLATE, 'r') as file:
        content = file.read()
    content = content.replace("[internal_ip]", internal_ip)
    content = content.replace("[daisy_uid]", str(DAISY_UID))
    content = content.replace("[daisy_gid]", str(DAISY_GID))
    if len(controller_hosts_ip) == 1:
        content = content.replace('[node_input]', "")
        content = content.replace('[node_action]', "")
    else:
        node_input = f"input(type=\"imudp\" " \
                     f"address=\"{daisy_management_ip}\" " \
                     f"port=\"18234\" ruleset=\"remote\")"
        content = content.replace('[node_input]', node_input)
        other_ctl_ip = [ip for ip in controller_hosts_ip
                        if ip != daisy_management_ip]
        action = "\n".join(
            [f"action(type=\"omfwd\" target=\"{ip}\" "
             f"port=\"18234\" protocol=\"udp\" address=\"{daisy_management_ip}\" "
             f"template=\"MetaDataTemplate\")"
             for ip in other_ctl_ip])
        content = content.replace('[node_action]', action)
    with open('/etc/rsyslog.conf', 'w') as file:
        file.write(content)
    LOG.info('end generate rsyslog conf file')


def modify_log_agent_conf(internal_ip):
    with open(LOG_AGENT_CONF, 'r') as f:
        content = f.read()
    content = content.replace('[internal_ip]', internal_ip)
    with open(LOG_AGENT_CONF, 'w') as f:
        f.write(content)


def gen_log_server_conf(config):
    daisy_db_connection = config.get(
        'DEFAULT', 'daisy_db_connection', fallback=None)
    if not daisy_db_connection:
        LOG.info('daisy db connection is empty, no need set rsyslog conf')
        return
    LOG.info('start generate rsyslog conf file')
    controller_hosts_ip = get_daisy_hosts_ip(daisy_db_connection)
    daisy_management_ip = config.get('DEFAULT', 'daisy_management_ip')
    daisy_api_conf = ConfigParser()
    daisy_api_conf.read(DAISY_API_CONF)
    internal_ip = daisy_api_conf.get('DEFAULT', 'internal_ip', fallback=None)
    modify_rsyslog_conf(controller_hosts_ip, daisy_management_ip, internal_ip)
    modify_log_agent_conf(internal_ip)


def ensure_certificates(_config: Any) -> None:
    cert_generator.ensure_certificates()


def main() -> None:
    config = ConfigParser()
    config.read(BASE_CONF)
    gen_funcs: List[Callable[[Any], None]] = [
        gen_daisy_api_conf,
        gen_calla_api_conf,
        gen_daisy_registry_conf,
        gen_discoverd_conf,
        gen_horizon_conf,
        gen_daisyrc_admin,
        gen_daisy_install_conf,
        gen_log_server_conf,
        ensure_certificates
    ]

    for func in gen_funcs:
        func(config)


# Started by AICoder, pid:g4a90zd9cf287821411309af80c4452daa45110b
def fix_confs_for_tmp_upgrade_container():
    if not os.path.exists(os.readlink(DAISY_API_CONF)):
        os.makedirs('/var/lib/configs/daisy', exist_ok=True)
        shutil.copy2(
            '/var/lib/daisy/rootfs_readonly_bak/config_files/daisy/daisy-api.conf',
            '/var/lib/configs/daisy/daisy-api.conf')
    if not os.path.exists(os.readlink(DAISY_REGISTRY_CONF)):
        shutil.copy2(
            '/var/lib/daisy/rootfs_readonly_bak/config_files/daisy/daisy-registry.conf',
            '/var/lib/configs/daisy/daisy-registry.conf')
    if not os.path.exists(os.readlink(CALLA_API_CONF)):
        os.makedirs('/var/lib/configs/calla', exist_ok=True)
        shutil.copy2(
            '/var/lib/daisy/rootfs_readonly_bak/config_files/calla/calla-api.conf',
            '/var/lib/configs/calla/calla-api.conf')
    if not os.path.exists(os.readlink(HORIZON_CONF)):
        os.makedirs('/var/lib/configs/horizon', exist_ok=True)
        shutil.copy2(
            '/var/lib/daisy/rootfs_readonly_bak/config_files/horizon/horizon.conf',
            '/var/lib/configs/horizon/horizon.conf')
    if not os.path.exists(os.readlink(DAISY_INSTALL_CONF)):
        os.makedirs('/var/lib/configs/daisy_install', exist_ok=True)
        shutil.copy2(
            '/var/lib/daisy/rootfs_readonly_bak/config_files/daisy_install/daisy.conf',
            '/var/lib/configs/daisy_install/daisy.conf')
# Ended by AICoder, pid:g4a90zd9cf287821411309af80c4452daa45110b


def gen_base_confs_for_pre_hook():
    fix_confs_for_tmp_upgrade_container()
    config = ConfigParser()
    config.read(BASE_CONF)
    gen_funcs = [
        gen_daisy_api_conf,
        gen_calla_api_conf,
        gen_daisy_registry_conf,
        gen_daisy_install_conf
    ]
    for func in gen_funcs:
        func(config)


if __name__ == '__main__':
    if len(sys.argv) <= 1:
        main()
    else:
        gen_base_confs_for_pre_hook()
# Ended by AICoder, pid:j24d2vcb7ef4da1147280a876501924b5fa55fe5
