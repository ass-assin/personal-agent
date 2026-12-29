    if [ -n "$management_vip" ]
    then
        log "update management_vip: $management_vip"
        ipcalc -6 -c $management_vip &>/dev/null
        if [ $? -eq 0 ]; then
            sed -i "s/127.0.0.1/[${management_vip,,}]/g" $NGINX_DAISY_CONF
        else
            sed -i "s/127.0.0.1/$management_vip/g" $NGINX_DAISY_CONF
        fi
    fi
