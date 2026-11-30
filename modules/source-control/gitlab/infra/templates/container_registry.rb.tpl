# ADP managed container registry. GitLab still owns token authentication.
# CloudFront and the existing ALB terminate TLS; the backend is loopback-only.
registry_external_url 'https://${registry_host}'
registry['enable'] = true
registry['registry_http_addr'] = '127.0.0.1:5000'
registry_nginx['enable'] = false
registry['database'] = { 'enabled' => false }
registry['storage'] = {
  'filesystem' => { 'rootdirectory' => '/var/opt/gitlab/gitlab-rails/shared/registry' }
}

# Append to the existing GitLab server, retaining its health/SSO configuration.
# The native endpoint's /gitlab origin path maps Docker's root /v2 requests here.
nginx['custom_gitlab_server_config'] = nginx['custom_gitlab_server_config'].to_s + <<'ADP_REGISTRY_PROXY'
location = /gitlab/v2 { return 301 /v2/; }
location ^~ /gitlab/v2/ {
  proxy_pass http://127.0.0.1:5000/v2/;
  proxy_http_version 1.1;
  proxy_set_header Host $http_host;
  proxy_set_header X-Forwarded-Host $http_host;
  proxy_set_header X-Forwarded-Proto https;
  proxy_set_header Connection "";
  proxy_request_buffering off;
  proxy_buffering off;
  client_max_body_size 0;
  proxy_read_timeout 900;
}
ADP_REGISTRY_PROXY
