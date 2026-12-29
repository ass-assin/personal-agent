def __modify_directory_permissions(self, host: Host):
    chmod_cmds = [
        'if [ -d "/home/daisy" ];then sudo chmod 750 /home/daisy;fi',
        'if [ -d "/home/provider_install" ];then sudo chmod 750 /home/provider_install;fi',
        'sudo rm -rf /home/tecs/.syskey']
    for chmod_cmd in chmod_cmds:
        host.ssh_execute_check_out(chmod_cmd)
