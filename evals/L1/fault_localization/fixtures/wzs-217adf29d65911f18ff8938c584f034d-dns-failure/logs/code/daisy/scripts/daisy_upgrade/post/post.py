# Excerpt: tools/docker/docker-file/daisy/scripts/daisy_upgrade/post/post.py (lines 127-141)
while True:
    try:
        for index in range(last_successful_index, len(funcs)):
            func = funcs[index]
            LOG.info(f'start to execute {func.__name__}')
            func(ctx)
            LOG.info(f'execute {func.__name__} succeed')
            last_successful_index = index + 1
        break
    except Exception as e:
        if time.time() - start_time > timeout:
            LOG.error("Operation timed out after {} seconds".format(timeout))
            raise Exception(f"post hook exec failed: {e}")
        time.sleep(5)
