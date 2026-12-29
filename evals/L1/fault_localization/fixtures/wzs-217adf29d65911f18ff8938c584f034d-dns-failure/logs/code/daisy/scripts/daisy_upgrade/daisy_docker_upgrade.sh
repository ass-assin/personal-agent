# Excerpt: tools/docker/docker-build/scripts/daisy_docker_upgrade.sh
execute_post_hook() {
    ...
    [[ "$?" != 0 ]] && { prt "error:post hook failed"; return 1; }
}
upgrade_daisy_master() {
    ...
    execute_post_hook
    ...
        return 103
}
101) set_upgrade_failed "db migration failed" ;;
102) set_upgrade_failed "upgrade daisy container failed" ;;
103) set_upgrade_failed "post hook execution failed" ;;
