#!/bin/bash
# shellcheck disable=SC1091,SC2155

log_file=/var/log/daisy/entrypoint.log
source /var/lib/daisy/scripts/logger.sh -f "$log_file"

setup_ssh_key_dir(){
  local ssh_key_dir=$1
  local owner=$2

  mkdir -p "$ssh_key_dir"
  chmod 700 "$ssh_key_dir"

  [ -n "$owner" ] && chown -R "$owner" "$ssh_key_dir"
  [ -f "$ssh_key_dir/id_rsa" ] && chmod 600 "$ssh_key_dir/id_rsa"
  [ -f "$ssh_key_dir/id_rsa.pub" ] && chmod 644 "$ssh_key_dir/id_rsa.pub"
}

prepare_ssh_configs(){
  setup_ssh_key_dir "/root/.ssh" "root:root"
  setup_ssh_key_dir "/var/lib/daisy/.ssh" "daisy:daisy"
}

generate_supervisord_conf(){
  cp -f /var/lib/daisy/rootfs_readonly_bak/etc/supervisord.conf.backup /var/lib/configs/supervisord.conf
  chown daisy:daisy /etc/supervisord.conf
  chmod 640 /etc/supervisord.conf
  cat << EOF >> /etc/supervisord.conf
[program:bttracker]
user=daisy
command=/usr/bin/python /var/lib/daisy/tracker_server_python3/bttrack.py --bind $IP_ADDR_MANAGEMENT --port 18998 --dfile /var/log/daisy/bttracker/downloader.txt --reannounce_interval 15 --logfile /var/log/daisy/bttracker.log --timeout_downloaders_interval 1200 --ipv6_enabled 1 --ipv6_binds_v4 0 --compact_reqd 0
stopasgroup = true
killasgroup = true

[program:mysqld]
command = /usr/sbin/mysqld --defaults-file=/etc/my.cnf --basedir=/usr --datadir=/var/lib/mysql --user=mysql
stopasgroup = true
killasgroup = true
environment = UMASK=0640, UMASK_DIR=0750

[program:daisy-api]
user=daisy
umask=027
environment = HOME=/var/lib/daisy
command=/usr/bin/python3 /usr/bin/daisy-api --config-file /etc/daisy/daisy-api.conf
stopasgroup = true
killasgroup = true
autorestart = true

[program:daisy-registry]
user=daisy
command=/usr/bin/python3 /usr/bin/daisy-registry --config-file /etc/daisy/daisy-registry.conf
stopasgroup = true
killasgroup = true
autorestart = true

[program:calla-api]
user=daisy
umask=027
environment = HOME=/var/lib/calla
command=/usr/bin/python3 /usr/bin/calla-api --config-file /etc/calla/calla-api.conf
stopasgroup = true
killasgroup = true
autorestart = true

[program:daisy_daemon]
user=daisy
umask=027
environment = HOME=/var/lib/daisy
command=/usr/bin/python /home/daisy_daemon.py
stopasgroup = true
killasgroup = true
autorestart = true

[program:websocket-server]
user=daisy
umask=027
command=/usr/bin/python3 /usr/bin/websocket-server
stopasgroup = true
killasgroup = true
autorestart = true

[program:horizon]
user=daisy
umask=027
command=/usr/bin/python3 /usr/bin/horizon --config-file /etc/horizon/horizon.conf
stopasgroup = true
killasgroup = true
autorestart = true

[program:rsyslog]
command=bash -c "sudo rm -f /var/run/rsyslogd.pid; exec /usr/sbin/rsyslogd -n"
stopasgroup = true
killasgroup = true
autorestart = true
startsecs = 0
EOF

  if crudini --get /var/lib/configs/base.conf DEFAULT daisy_db_connection > /dev/null; then
    crudini --del /etc/supervisord.conf program:mysqld
    rm -rf /var/lib/mysql/*
  fi
}

clean_cluster_list(){
  [ -f "/tmp/temp_files/cluster-list" ] && { rm -rf "/tmp/temp_files/cluster-list"; }
  [ -f "/tmp/temp_files/slience-install-list" ] && { rm -rf "/tmp/temp_files/slience-install-list"; }
}

clean_daisy_collect_result(){
  rm -rf "/tmp/launch_on_demand/daisy_collect_result.json"
}

prepare_component_configs(){
  while true; do
    prt "start to exec rootfs_readonly_patch.sh"
    sh /var/lib/daisy/scripts/rootfs_readonly/rootfs_readonly_patch.sh start

    prt "generate component configs"
    if ! python /var/lib/daisy/scripts/entrypoint/confgen.py; then
      prt "failed to generate component configs"
      sleep 5
    else
      break
    fi
  done
}

main(){
  prepare_component_configs
  prt "prepare component configs successfully"

  prt "start to prepare ssh configs"
  prepare_ssh_configs
  prt "prepare ssh configs done"

  prt "start to generate supervisord config"
  generate_supervisord_conf
  prt "generate supervisord config done"

  prt "start to clean cluster list"
  clean_cluster_list
  prt "clean cluster list done"

  prt "start to clear daisy_collect_result.json"
  clean_daisy_collect_result
  prt "clear daisy_collect_result.json done"

  prt "start supervisord"
  local supervisord_log_file=$(crudini --get /etc/supervisord.conf supervisord logfile)
  exec /usr/bin/supervisord -c /etc/supervisord.conf >/dev/null 2>>"${supervisord_log_file}"
}

main >> "${log_file}" 2>&1
