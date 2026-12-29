#!/bin/bash
# shellcheck disable=SC1010,SC1091,SC2006,SC2046,SC2086,SC2155,SC2181,SC2034,SC2154

old_container=$1
new_container=$2
nicname=$3
unmanaged=$5
daisy_role=$6
new_version_id=$7
upgrade_hosts_id=$8

upgrade_log=/var/log/daisy/daisy_docker_upgrade.log
source /var/lib/daisy/scripts/logger.sh -f ${upgrade_log}
source /var/lib/daisy/scripts/daisy_base.sh

upgrade_conf='/var/lib/daisy/scripts/daisy_upgrade.conf'
docker_image=''
tcf_scenario_id=""
host_configs_dir="/home/daisyData/conf/configs"
ctr_configs_dir="/var/lib/configs"
base_conf_file="${host_configs_dir}/base.conf"
ctr_names_file="/home/daisyData/workdata/config_for_rollback/container_names.txt"
is_ha="true"

function get_old_ctr_name_by_pattern() {
    local pattern=$1
    sudo ${old_ctr_cli} ps -f name=daisy -a --format '{{.Names}}' | grep -m 1 -E "^${pattern}$"
}

function set_old_ctr_vars_by_pattern() {
    local pattern=$1
    local runtimes=("containerd" "docker")
    for old_runtime in "${runtimes[@]}"; do
        old_ctr_cli=$(get_runtime_cli "${old_runtime}")
        local ctr_name=$(get_old_ctr_name_by_pattern "${pattern}")
        if [ -n "${ctr_name}" ]; then
            if [ "${old_container}" != "${ctr_name}" ]; then
                prt "set old_container var from ${old_container} to ${ctr_name}"
                old_container="${ctr_name}"
            fi
            return 0
        fi
    done
    return 1
}

set_ctr_runtime_and_cli_vars() {
    if sudo test -f ${base_conf_file}; then
        tcf_scenario_id=$(sudo grep tcf_scenario_id ${base_conf_file} | cut -d = -f 2 | tr -d " ")
        daisy_mgnt_ip=$(sudo grep daisy_management_ip ${base_conf_file} | cut -d = -f 2 | tr -d " ")
        local runtime_file="/home/daisyData/workdata/config_for_rollback/${new_container}/ip_${daisy_mgnt_ip}_container_runtime.json"
        if sudo test -f ${runtime_file}; then
            old_runtime=$(sudo jq -r '.before_upgrade.runtime' ${runtime_file})
            old_ctr_cli=$(get_runtime_cli "${old_runtime}")
            old_container=$(sudo jq -r '.before_upgrade.name' ${runtime_file})
            new_runtime=$(sudo jq -r '.after_upgrade.runtime' ${runtime_file})
            new_ctr_cli=$(get_runtime_cli "${new_runtime}")
            return 0
        fi
    fi

    if ! set_old_ctr_vars_by_pattern "${old_container}"; then
        # 节点替换恢复的容器名称为daisy，和其他节点可能不一致。
        # 老版本daisy升级时会将主节点旧容器名传参到其他节点脚本，导致入参旧容器名和实际可能对不上。
        if ! set_old_ctr_vars_by_pattern "daisy.*"; then
            prt "old daisy container not found"
            return 1
        fi
    fi

    if [ -z "${tcf_scenario_id}" ]; then
        tcf_scenario_id=$(sudo ${old_ctr_cli} exec "${old_container}" python /home/get_global_config.py) || { prt "get tcf_scenario_id failed"; return 1; }
    fi
    if [ "${old_runtime}" == "containerd" ]; then
        new_runtime="containerd"
    else
        new_runtime="docker"
    fi
    new_ctr_cli=$(get_runtime_cli "${new_runtime}")
}

anti_construct_base_conf() {
    if sudo test -f ${base_conf_file}; then
        tcf_scenario_id=$(sudo grep tcf_scenario_id ${base_conf_file} | cut -d = -f 2 | tr -d " ")
        daisy_mgnt_ip=$(sudo grep daisy_management_ip ${base_conf_file} | cut -d = -f 2 | tr -d " ")

        if ! sudo grep -q "^container_runtime" "${base_conf_file}"; then
            prt "add container_runtime for base conf"
            sudo sed -i "/^container_name =/a container_runtime = ${old_runtime}" "${base_conf_file}"
        fi

        return 0
    fi
    prt "base.conf is not existed, start to generate it"
    sudo mkdir -p /home/daisyData/conf/configs
    daisy_db_connection=$(sudo ${old_ctr_cli} exec "$old_container" crudini --get /etc/daisy/daisy-api.conf database connection) || { prt "get daisy_db_connection failed"; return 1; }
    calla_db_connection=$(sudo ${old_ctr_cli} exec "$old_container" crudini --get /etc/calla/calla-api.conf database connection) || { prt "get calla_db_connection failed"; return 1; }
    keystone_password=$(sudo ${old_ctr_cli} exec "$old_container" crudini --get /etc/daisy/daisy-api.conf DEFAULT password) || { prt "get keystone_password failed"; return 1; }
    daisy_mgnt_ip=$(sudo ${old_ctr_cli} exec "$old_container" crudini --get /var/lib/daisy/daisy_install/daisy.conf DEFAULT daisy_management_ip) || { prt "get daisy_mgnt_ip failed"; return 1; }
    tcf_scenario_id=$(sudo ${old_ctr_cli} exec "$old_container" python /home/get_global_config.py 2>/dev/null) || { prt "get tcf_scenario_id failed"; return 1; }
    daisy_net_mgnt_vip=$(sudo ${old_ctr_cli} exec "$old_container" bash -c "crudini --get /etc/ironic-discoverd/discoverd_net_mgnt.conf discoverd listen_address || true")
    cat << EOF | sudo tee ${base_conf_file} > /dev/null
[DEFAULT]
daisy_management_ip = $daisy_mgnt_ip
daisy_db_connection = $daisy_db_connection
calla_db_connection = $calla_db_connection
container_name = $new_container
container_runtime = $old_runtime
keystone_password = $keystone_password
tcf_scenario_id = $tcf_scenario_id
daisy_net_mgnt_vip = $daisy_net_mgnt_vip
EOF
    sudo chown daisy:daisy -R /home/daisyData/conf
    sudo chmod 600 ${base_conf_file}
    prt "generate base.conf success"
}

update_base_conf_container_name(){
    local new_container=$1
    sudo sed -i "s/container_name = .*/container_name = $new_container/" ${base_conf_file}
}

update_base_conf_container_runtime(){
    local new_runtime=$1
    sudo sed -i "s/container_runtime = .*/container_runtime = $new_runtime/" ${base_conf_file}
}

correct_daisy_pcs_resources(){
    if ! sudo pcs resource show daisy_docker_manage_res | grep -q "on-fail=restart"; then
        prt "sudo pcs resource add daisy_docker_manage_res stop option"
        sudo pcs resource op remove daisy_docker_manage_res stop
        sudo pcs resource update daisy_docker_manage_res op stop interval=0 timeout=580
        sudo cibadmin -M --xml-text '<op id="daisy_docker_manage_res-stop-timeout-580" name="stop" on-fail="restart"/>'
    fi
    if ! sudo pcs resource show daisy_syncthing | grep -q "on-fail=restart"; then
        prt "sudo pcs resource add daisy_syncthing stop option"
        sudo pcs resource op remove daisy_syncthing stop
        sudo pcs resource update daisy_syncthing op stop interval=0 timeout=190
        sudo cibadmin -M --xml-text '<op id="daisy_syncthing-stop-timeout-190" name="stop" on-fail="restart"/>'
    fi
    prt "sudo pcs resource clear daisy_mgnt_vip --retry_wait=12"
    sudo pcs resource clear daisy_mgnt_vip --retry_wait=12
    prt "adjust daisy ha resource constraint"
    sudo pcs constraint colocation remove daisy_docker_manage_res-master daisy_mgnt_vip
    sudo pcs constraint colocation add daisy_docker_manage_res-master with daisy_mgnt_vip
    sudo pcs constraint order start daisy_mgnt_vip then promote daisy_docker_manage_res
    sudo pcs resource meta daisy_docker_manage_res migration-threshold=5 resource-stickiness=100 failure-timeout=600s
}

execute_pre_hook(){
    local launch_on_demand_env='False'
    if is_launch_on_demand_enabled; then
        launch_on_demand_env='True'
    fi
    prt "pre hook launch_on_demand env: ${launch_on_demand_env}"

    local syskey_mount_opt=""
    if sudo test -f "${host_configs_dir}/.syskey"; then
        syskey_mount_opt="-v ${host_configs_dir}/.syskey:${ctr_configs_dir}/.syskey:ro"
    fi
    prt "pre hook syskey_mount_opt: ${syskey_mount_opt:-none}"

    for i in {1..60}; do
        sudo ${new_ctr_cli} run --rm \
            --net=host \
            --privileged \
            -e launch_on_demand=${launch_on_demand_env} \
            -v ${base_conf_file}:${ctr_configs_dir}/base.conf:ro \
            ${syskey_mount_opt} \
            -v /home/daisyData/daisylog:/var/log \
            -v /home/daisyData/daisy_sshkey:/var/lib/daisy/.ssh \
            -v /home/daisyData/sshkey:/root/.ssh \
            -v /etc/localtime:/etc/localtime:ro \
            "${new_image}" \
            bash -c "python /var/lib/daisy/scripts/entrypoint/confgen.py pre && python /var/lib/daisy/scripts/daisy_upgrade/pre/pre.py"
        if [[ "$?" -eq 0 ]]; then
            prt "execute pre hook success"
            return 0
        fi
        prt "continue execute pre hook ..."
        sleep 5
    done

    prt "error: execute pre hook time out"
    return 1
}

wait_entrypoint_finish() {
    for i in {1..60}; do
        container_processes=$(sudo ${new_ctr_cli} exec "$new_container" ps -ef)
        if [[ "$?" -eq 0 ]] && echo "$container_processes" | grep -q "/usr/bin/supervisord"; then
            prt "entrypoint have exec finish, start to execute post hook..."
            return 0
        fi
        prt "continue wait entrypoint exec finish ..."
        sleep 5
    done

    prt "error: waiting for entrypoint to finish timed out"
    return 1
}

execute_post_hook() {
    if ! wait_entrypoint_finish; then
        return 1
    fi
    local custom_part=$(sudo test -e /root/os.json && sudo jq -r .customize_image_partition /root/os.json)
    local daisy_version=$(rpm -q daisy --qf "%{VERSION}-%{RELEASE}\n" | sed 's/\.[^.]*$//')
    sudo ${new_ctr_cli} exec -e customize_image_partition="${custom_part}" "$new_container" python /var/lib/daisy/scripts/daisy_upgrade/post/post.py "${upgrade_hosts_id}" --daisy-version "${daisy_version}" --version-id "${new_version_id}"
    [[ "$?" != 0 ]] && { prt "error:post hook failed"; return 1; }
    if [ "$unmanaged" == "True" ]; then
        correct_daisy_pcs_resources
    fi
    return 0
}

recover_pcs_resources() {
    if [ "$unmanaged" == "True" ]; then
        prt "recover daisy pcs resources"
        sudo pcs resource enable daisy_syncthing-clone
        sudo pcs property set unmanaged=false --wait=600
        sudo pcs resource meta daisy_docker_manage_res is-managed=True
        sudo pcs resource manage daisy_mgnt_vip
    fi
}

set_upgrade_failed() {
    local error_msg=${1:-"unknown error"}
    prt "master daisy upgrade failed: $error_msg"
    sudo ${new_ctr_cli} run --rm \
        --net=host \
        --privileged \
        -v /home/daisyData/conf/configs:/var/lib/configs \
        -v /home/daisyData/daisylog:/var/log \
        -v /etc/localtime:/etc/localtime:ro \
        "${new_image}" \
        python /var/lib/daisy/scripts/daisy_upgrade/set_daisy_status.py upgrade failed "" "${new_version_id}" -host_ids="${upgrade_hosts_id}" --error_msg="${error_msg}"
}

set_upgrade_success() {
    prt "master daisy upgrade success, new_version_id: $new_version_id"
    daisy_version=$(rpm -q daisy --qf "%{VERSION}-%{RELEASE}\n" | sed 's/\.[^.]*$//')
    sudo ${new_ctr_cli} run --rm \
        --net=host \
        --privileged \
        -v /home/daisyData/conf/configs:/var/lib/configs \
        -v /home/daisyData/daisylog:/var/log \
        -v /etc/localtime:/etc/localtime:ro \
        "${new_image}" \
        python /var/lib/daisy/scripts/daisy_upgrade/set_daisy_status.py upgrade success "${daisy_version}" "${new_version_id}" -host_ids="${upgrade_hosts_id}"
}

run_cmd_if_master() {
    if [ "$daisy_role" == "master" ]; then "$@"; fi
}

is_new_ctr_running() {
    sudo ${new_ctr_cli} inspect -f '{{.State.Running}}' "${new_container}" | grep -q 'true'
}

_upgrade_from_docker_to_docker() {
    generate_daisy_upgrade_conf "${daisy_mgnt_ip}" "" "$old_container" "$new_container" "$is_ha"
    prt "run docker-manage upgrade $upgrade_conf"
    sudo docker-manage upgrade $upgrade_conf || { prt "use docker manage upgrade daisy container failed"; return 1; }
}

_upgrade_from_docker_to_containerd() {
    config_run_opts "${daisy_mgnt_ip}" "" "$is_ha"
    sudo docker-manage stop ${old_container}
    sudo ${new_ctr_cli} run -d --name ${new_container} ${run_opts} ${new_image}
    if [ "$?" != 0 ]; then
        prt "run new ${new_runtime} container failed"
        sudo ${new_ctr_cli} rm -f ${new_container}
        sudo docker-manage start ${old_container}
        return 1
    fi
}

_upgrade_from_containerd_to_containerd() {
    config_run_opts "${daisy_mgnt_ip}" "" "$is_ha"
    sudo ${old_ctr_cli} stop ${old_container}
    sudo ${new_ctr_cli} run -d --name ${new_container} ${run_opts} ${new_image}
    if [ "$?" != 0 ]; then
        prt "run new ${new_runtime} container failed"
        sudo ${new_ctr_cli} rm -f ${new_container}
        sudo ${old_ctr_cli} start ${old_container}
        return 1
    fi
}

_upgrade_to_new_runtime() {
    if [ "${old_runtime}" == "containerd" ] && [ "${new_runtime}" == "containerd" ]; then
        _upgrade_from_containerd_to_containerd
    elif [ "${old_runtime}" == "docker" ] && [ "${new_runtime}" == "containerd" ]; then
        _upgrade_from_docker_to_containerd
    elif [ "${old_runtime}" == "docker" ] && [ "${new_runtime}" == "docker" ]; then
        _upgrade_from_docker_to_docker
    else
        prt "invalid runtime: ${old_runtime} to ${new_runtime}"
        return 1
    fi
}

_clean_old_daisy_res() {
    if [ "${old_runtime}" == "containerd" ]; then
        prt "try clean old container ${old_container} and image"
        local old_image=$(get_container_image "${old_runtime}" "${old_container}")
        if [ -n "${old_image}" ]; then
            sudo ${old_ctr_cli} rm -f ${old_container}
            sudo ${old_ctr_cli} rmi ${old_image}
        fi
    elif [ "${old_runtime}" == "docker" ] && [ "${new_runtime}" == "containerd" ]; then
        # 有些旧版本daisy在代码流程中会docker load新镜像
        sudo docker rmi ${new_image} 2>/dev/null
    fi
}

clean_new_runtime_container() {
  prt "clean new container cmd: ${new_ctr_cli} rm -f ${new_container}"
  sudo ${new_ctr_cli} rm -f ${new_container}
}

load_selinux_policy() {
    bash /var/lib/daisy/scripts/selinux_policy/load_selinux_policy.sh
}

upgrade_daisy_container() {
    if is_new_ctr_running; then
        prt "new container ${new_container} is running, skip upgrade"
    else
        prt "new container ${new_container} not running, start to upgrade"
        upgrade_pre
        clean_new_runtime_container
        load_selinux_policy || return 1
        _upgrade_to_new_runtime
        if [ "$?" != 0 ]; then
            prt "upgrade container from ${old_runtime} to ${new_runtime} failed"
            return 1
        fi
    fi
    _clean_old_daisy_res
    sudo ${new_ctr_cli} exec "$new_container" bash -c "sh /var/lib/daisy/scripts/rootfs_readonly/rootfs_readonly_patch.sh deploy_upgrade"
    if [ "$?" != 0 ]; then
        prt "execute rootfs_readonly_patch.sh deploy_upgrade failed in ${new_container}"
        return 1
    fi
    update_base_conf_container_name "${new_container}"
    update_base_conf_container_runtime "${new_runtime}"
    upgrade_post
}

upgrade_daisy_slave() {
    upgrade_daisy_container || return 1
}

upgrade_daisy_master() {
    execute_pre_hook
    if [ "$?" != 0 ]; then
        prt "Pre hook execution failed"
        return 101  # 使用不同的错误码区分不同阶段的错误
    fi

    upgrade_daisy_container
    if [ "$?" != 0 ]; then
        prt "Container upgrade failed"
        return 102
    fi

    execute_post_hook
    if [ "$?" != 0 ]; then
        prt "Post hook execution failed"
        return 103
    fi

    return 0
}

execute_post_extension_point() {
    local extension_script="/paasdata/op-data/extension_points/daisy/extension_points_entry.sh"
    if [ ! -f "${extension_script}" ]; then
        prt "extension script ${extension_script} not exist, skip"
        return 0
    fi

    prt "executing post extension script on ${daisy_role} node"
    timeout 600 "${extension_script}" --phase post_upgrade --node_type "${daisy_role}"
    local ret=$?

    if [ ${ret} -eq 0 ]; then
        prt "post extension script executed successfully"
        return 0
    elif [ ${ret} -eq 124 ]; then
        prt "post extension script timed out after 10 minutes"
        if [ "$daisy_role" == "master" ]; then
            set_upgrade_failed "post extension script execution timed out"
        fi
        return 1
    else
        prt "post extension script failed with return code ${ret}"
        if [ "$daisy_role" == "master" ]; then
            set_upgrade_failed "post extension script execution failed"
        fi
        return 1
    fi
}

inc_backup_os() {
    if [[ "$need_os_backup" == "False" ]]; then
        prt "skip inc_backup_os, tcf_scenario_id is ${tcf_scenario_id}, need_os_backup is ${need_os_backup}"
        return 0
    fi
    prt "run inc_backup_os.py in daisy master container"
    error_output=$(sudo ${new_ctr_cli} exec "$new_container" python /var/lib/daisy/scripts/daisy_upgrade/post/inc_backup_os.py $upgrade_hosts_id)
    ret=$?
    if [ $ret == 0 ]; then
        return 0
    fi

    prt "inc_backup_os failed, error output: ${error_output}"
    set_upgrade_failed "${error_output}"
    return 1
}

set_daisy_host_role(){
    if [[ -z "${daisy_role}" ]]; then
        prt "old version upgrade to new daisy_role is empty"

        if [[ "${unmanaged}" == "False" ]]; then
            prt "unmanage is False, set daisy_role to slave"
            daisy_role="slave"
            return
        fi

        if sudo pcs resource show daisy_mgnt_vip &>/dev/null; then
            prt 'unmanage is True and daisy_mgnt_vip exist, set daisy_role to master and unmanaged to True'
            daisy_role="master"
            unmanaged="True"
        else
            prt 'unmanage is True and daisy_mgnt_vip not exist, set daisy_role to master and unmanaged to False'
            daisy_role="master"
            unmanaged="False"
        fi
    fi
}

detect_daisy_is_ha_scenario() {
    if check_is_single_node "$daisy_role" "$unmanaged"; then
        is_ha="false"
    fi
}

backup_daisy_config_files() {
    config_path_on_node="/home/daisyData/workdata/config_for_rollback/${new_container}"
    node_config="${config_path_on_node}/ip_${daisy_mgnt_ip}_node_config.tar.gz"
    container_config="${config_path_on_node}/ip_${daisy_mgnt_ip}_container_config.tar.gz"

    if [ -d "$config_path_on_node" ] && [ -f "$node_config" ] && [ -f "$container_config" ]; then
        prt "Backup files already exist in ${config_path_on_node}, skip backup step"
    else
        prt "start package_daisy_config_files"
        package_daisy_config_files "$new_container"
    fi
}

upgrade() {
    load_daisy_docker_image
    if [ $? -ne 0 ]; then
        prt "load daisy docker image failed"
        if [ "$daisy_role" == "master" ]; then
            load_error_msg="load daisy docker image failed"
            sudo ${old_ctr_cli} exec "${old_container}" python /var/lib/daisy/scripts/daisy_upgrade/set_daisy_status.py upgrade failed "" "${new_version_id}" -host_ids="${upgrade_hosts_id}" --error_msg="${load_error_msg}"
        fi
        return 1
    fi
    prt "upgrade_hosts_id: $upgrade_hosts_id"
    config_daisy_container_image
    prt "begin upgrade daisy"
    anti_construct_base_conf
    if [[ "$?" != 0 ]]; then
        prt 'anti construct base conf failed'
        run_cmd_if_master set_upgrade_failed "anti construct base conf failed"
        return 1
    fi

    prt "old container is $old_container, new container is ${new_container}, management ip is ${daisy_mgnt_ip}, tcf_scenario_id is ${tcf_scenario_id}"
    backup_daisy_config_files
    prt "prepare done, next start to upgrade daisy container"
    if [ "$daisy_role" != "master" ]; then
        upgrade_daisy_slave || return 1
        # Executing extension point must be the last step
        execute_post_extension_point || return 1
    else
        upgrade_daisy_master
        ret=$?
        if [ "$ret" != 0 ]; then
            recover_pcs_resources
            case $ret in
                101) set_upgrade_failed "db migration failed" ;;
                102) set_upgrade_failed "upgrade daisy container failed" ;;
                103) set_upgrade_failed "post hook execution failed" ;;
                *) set_upgrade_failed "unknown error during master upgrade" ;;
            esac
            return 1
        fi
        recover_pcs_resources
        inc_backup_os || return 1
        # Executing extension point must be the last step
        execute_post_extension_point || return 1
        set_upgrade_success
    fi
    prt "upgrade daisy success"
}

launch_on_demand() {
    sudo ${new_ctr_cli} cp ${new_container}:/var/lib/daisy/paas/launch_on_demand/agile_upgrade_restore.sh /home/tecs/
    sudo ${new_ctr_cli} cp ${new_container}:/var/lib/daisy/paas/launch_on_demand/daisy_collect.sh /home/tecs/
    sudo ${new_ctr_cli} cp ${new_container}:/var/lib/daisy/paas/launch_on_demand/start_services.sh /home/tecs/
    sudo chmod 750 /home/tecs/agile_upgrade_restore.sh
    sh /home/tecs/agile_upgrade_restore.sh
}

clean_after_upgrade() {
    if sudo test -d /home/daisyData/backup/switch_scenario2; then
        prt "remove switch_scenario2 backup dir"
        sudo rm -rf /home/daisyData/backup/switch_scenario2
    fi
    run_cmd_if_master sudo rm -rf ${ctr_names_file}
    sudo rm -rf /home/daisyData/dbsync/
    sudo rm -f /home/tecs/daisy_launch_on_demand.py
}

main() {
    set_daisy_host_role
    detect_daisy_is_ha_scenario
    prepare_tianzhu
    set_ctr_runtime_and_cli_vars
    if [ "$?" != 0 ]; then
        prt "set ctr runtime and cli vars failed"
        run_cmd_if_master recover_pcs_resources
        return 1
    fi
    prt "daisy container runtime upgrade from ${old_runtime} to ${new_runtime}"
    upgrade
    local ret=$?
    if [ "${ret}" -ne 0 ]; then
        return ${ret}
    fi
    launch_on_demand
    clean_after_upgrade
    prt "finish upgrade"
}

run_with_log main >/dev/null 2>&1
