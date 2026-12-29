def format_log(self, log_info):
    formatted_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    transaction_id = log_info.get("transaction_id", '')
    level = log_info.get("level", '')
    component = 'Daisy'
    message = log_info.get("message", '')
    log_str = f"{formatted_time} [{transaction_id}] [{level}] " \
              f"[] [{component}] {message}"
    log_json = json.dumps({"log": log_str})
    return log_json.encode('utf-8')
