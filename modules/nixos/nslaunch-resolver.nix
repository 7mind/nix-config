{ namespace, resolver }:

{
  "netns/${namespace}/resolv.conf".text = ''
    nameserver ${resolver}
    options timeout:2 attempts:2
  '';
  "netns/${namespace}/nsswitch.conf".text = ''
    passwd: files
    group: files
    shadow: files
    hosts: files dns
    networks: files
    services: files
    protocols: files
  '';
}
