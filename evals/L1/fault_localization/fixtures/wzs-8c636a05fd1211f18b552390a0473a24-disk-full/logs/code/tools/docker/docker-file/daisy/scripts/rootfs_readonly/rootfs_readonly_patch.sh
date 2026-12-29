#!/bin/bash
# shellcheck disable=SC2046

SCRIPT_NAME="$(basename "$(test -L "$0" && readlink "$0" || echo "$0")")"
prt() {
    local cur_time
    cur_time=$(date +"%Y-%m-%d %H:%M:%S.%3N")
    local content="${cur_time} ${SCRIPT_NAME} $*"
    echo -e "${content}"
}

backup_etc_and_conf() {
    prt "backup supervisord.conf"
    mkdir -p /var/lib/daisy/rootfs_readonly_bak/etc
    mv /etc/supervisord.conf.backup /var/lib/daisy/rootfs_readonly_bak/etc/supervisord.conf.backup
    ln -snf /var/lib/configs/supervisord.conf /etc/supervisord.conf

    prt "backup configs in /etc"
    mkdir -p /var/lib/daisy/rootfs_readonly_bak/config_files
    cp -r /etc/ironic-discoverd /var/lib/daisy/rootfs_readonly_bak/config_files/
    cp /var/lib/daisy/rootfs_readonly_bak/config_files/ironic-discoverd/discoverd.conf /var/lib/daisy/rootfs_readonly_bak/config_files/ironic-discoverd/discoverd_net_mgnt.conf
    ln -snf /var/lib/configs/ironic-discoverd/discoverd.conf /etc/ironic-discoverd/discoverd.conf
    ln -snf /var/lib/configs/ironic-discoverd/discoverd_pxe.conf /etc/ironic-discoverd/discoverd_pxe.conf
    ln -snf /var/lib/configs/ironic-discoverd/dnsmasq.conf /etc/ironic-discoverd/dnsmasq.conf
    ln -snf /var/lib/configs/ironic-discoverd/discoverd_net_mgnt.conf /etc/ironic-discoverd/discoverd_net_mgnt.conf

    cp -r /etc/daisy /var/lib/daisy/rootfs_readonly_bak/config_files/
    rm -rf /var/lib/daisy/rootfs_readonly_bak/config_files/daisy/ssl
    ln -snf /var/lib/configs/daisy/daisy-api.conf /etc/daisy/daisy-api.conf
    ln -snf /var/lib/configs/daisy/daisy-registry.conf /etc/daisy/daisy-registry.conf
    cp -r /etc/calla /var/lib/daisy/rootfs_readonly_bak/config_files/
    rm -rf /var/lib/daisy/rootfs_readonly_bak/config_files/calla/ssl
    ln -snf /var/lib/configs/calla/calla-api.conf /etc/calla/calla-api.conf
    cp -r /etc/horizon /var/lib/daisy/rootfs_readonly_bak/config_files/
    rm -rf /var/lib/daisy/rootfs_readonly_bak/config_files/horizon/ssl
    ln -snf /var/lib/configs/horizon/horizon.conf /etc/horizon/horizon.conf
    cp -r /var/lib/daisy/daisy_install /var/lib/daisy/rootfs_readonly_bak/config_files/
    ln -snf /var/lib/configs/daisy_install/daisy.conf /var/lib/daisy/daisy_install/daisy.conf

    ln -snf /var/lib/configs/rsyslog/rsyslog.conf /etc/rsyslog.conf
    mkdir -p /var/lib/daisy/rootfs_readonly_bak/config_files/fluent_bit
    mv /var/lib/daisy/scripts/fluent_bit.conf /var/lib/daisy/rootfs_readonly_bak/config_files/fluent_bit/fluent_bit.conf
    ln -snf /var/lib/configs/fluent_bit/fluent_bit.conf /var/lib/daisy/scripts/fluent_bit.conf

    prt "backup daisyrc_admin"
    mkdir -p /var/lib/daisy/rootfs_readonly_bak/exec_files
    mv /root/daisyrc_admin /var/lib/daisy/rootfs_readonly_bak/exec_files/
    ln -snf /var/lib/configs/daisy_tools/daisyrc_admin /root/daisyrc_admin
    mv /root/daisyrc_admin_v2 /var/lib/daisy/rootfs_readonly_bak/exec_files/
    ln -snf /var/lib/configs/daisy_tools/daisyrc_admin_v2 /root/daisyrc_admin_v2

    prt "process /run"
    mv /run /var/lib/daisy/rootfs_readonly_bak/
    ln -snf /var/lib/configs/run /run

    prt "precess mysql"
    mv /var/lib/mysql /var/lib/daisy/rootfs_readonly_bak/
    install -d -m 750 /var/lib/daisy/workdata/mysql
    chown -R daisy:daisy /var/lib/daisy/workdata/mysql
    ln -sf /var/lib/daisy/workdata/mysql /var/lib

    prt "backup pxe"
    mkdir -p /var/lib/daisy/workdata/pxe/{xinetd.d,dnsmasq.d,dnsmasq}
    chmod 750 /var/lib/daisy/workdata/pxe/{xinetd.d,dnsmasq.d,dnsmasq}
    rm -rf /etc/{xinetd.d,dnsmasq.d} /var/lib/dnsmasq
    ln -sf /var/lib/daisy/workdata/pxe/xinetd.d /etc
    ln -sf /var/lib/daisy/workdata/pxe/dnsmasq.d /etc
    ln -sf /var/lib/daisy/workdata/pxe/dnsmasq /var/lib

    prt "backup default key"
    mv /etc/.syskey /etc/.default_value
    ln -snf /var/lib/configs/.syskey /etc/.syskey

    prt "link daisy .ssh to calla .ssh"
    ln -snf /var/lib/daisy/.ssh /var/lib/calla/.ssh
}

fix_files_mode_build() {
    prt "fix file mode"
    chmod 640 /usr/lib/rpm/rpm.log /tmp/supervisord.log
    chmod 600 /etc/daisy/daisy-key.conf
    chmod 600 /var/lib/daisy/paas/encrypt_key.json
    chmod 600 /etc/openstack-dashboard/local_settings
    chown daisy:daisy /etc/openstack-dashboard/local_settings
}

restore_etc_and_conf() {
    prt "restore daisyrc_admin"
    mkdir -p /var/lib/configs/daisy_tools
    cp -r /var/lib/daisy/rootfs_readonly_bak/exec_files/daisyrc_admin /var/lib/configs/daisy_tools/daisyrc_admin
    cp -r /var/lib/daisy/rootfs_readonly_bak/exec_files/daisyrc_admin_v2 /var/lib/configs/daisy_tools/daisyrc_admin_v2

    prt "restore configs from /var/lib/daisy/rootfs_readonly_bak/config_files to /var/lib/configs"
    cp -r /var/lib/daisy/rootfs_readonly_bak/config_files/ironic-discoverd /var/lib/configs/
    cp -r /var/lib/daisy/rootfs_readonly_bak/config_files/daisy /var/lib/configs/
    cp -r /var/lib/daisy/rootfs_readonly_bak/config_files/calla /var/lib/configs/
    cp -r /var/lib/daisy/rootfs_readonly_bak/config_files/horizon /var/lib/configs/
    cp -r /var/lib/daisy/rootfs_readonly_bak/config_files/daisy_install /var/lib/configs/

    prt "restore fluent_bit"
    cp -r /var/lib/daisy/rootfs_readonly_bak/config_files/fluent_bit /var/lib/configs
    mkdir -p /var/lib/configs/rsyslog
    test -e /var/lib/configs/rsyslog/rsyslog.conf || touch /var/lib/configs/rsyslog/rsyslog.conf

    prt "restore default key"
    if [ -d /var/lib/configs ] && [ -r /var/lib/configs ] && [ ! -f /var/lib/configs/.syskey ]; then
        cp /etc/.default_value /var/lib/configs/.syskey
    fi

    prt "restore tmpfs dirs"
    sudo mkdir -p /home/tmp/ansible/root
    sudo mkdir -p /home/tmp/ansible/calla
    sudo mkdir -p /home/tmp/ansible/daisy
    sudo mkdir -p /home/tmp/calla/ceph_key
    sudo mkdir -p /home/tmp/daisy/os_rollback
    sudo mkdir -p /home/tmp/daisy/hosts_network_conf
    sudo mkdir -p /home/tmp/daisy/tecs/storage_auto_config/base
}

restore_other_files() {
    prt "restore /run"
    cp -r /var/lib/daisy/rootfs_readonly_bak/run /var/lib/configs/
    cp -r /var/lib/daisy/global_source/* /var/lib/daisy/global/
    cp -r /var/lib/calla/certificate_check_source/* /var/lib/calla/certificate_check/
    cp -r /var/lib/calla/storage_auto_config_source/* /var/lib/calla/storage_auto_config/
}


fix_files_mode_deploy() {
    chown -R daisy:daisy /var/lib/configs
    chown -R root:root /var/lib/configs/daisy_tools
    chown -R root:root /var/lib/configs/rsyslog
    setfacl --remove-all /var/lib/configs/calla/calla-api.conf
    chown -R daisy:daisy /home/tmp/calla
    chown -R daisy:daisy /home/tmp/daisy
    chown -R daisy:daisy /home/tmp/ansible/daisy
    chown -R daisy:daisy /home/tmp/ansible/calla
    chmod -R 750 /home/tmp
    chown -R daisy:daisy /var/lib/daisy/global
    chown -R daisy:daisy /var/lib/daisy/bt
    chown -R root:dnsmasq /var/lib/daisy/workdata/pxe/dnsmasq.d
    chown -R root:root /var/lib/daisy/workdata/pxe/xinetd.d
    chown -R root:dnsmasq /var/lib/daisy/workdata/pxe/dnsmasq
}

mode=$1
prt "rootfs_readonly mode is $mode"
if [ "$mode" == "build" ]; then
    backup_etc_and_conf
    fix_files_mode_build
elif [ "$mode" == "deploy_upgrade" ]; then
    restore_other_files
    fix_files_mode_deploy
elif [ "$mode" == "start" ]; then
    restore_etc_and_conf
    fix_files_mode_deploy
else
    prt "Invalid mode. Please use 'build' , 'start' or 'deploy_upgrade'."
fi
