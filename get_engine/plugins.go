package main

import (
 "net/url"
 "sort"
 "strings"
)

const maxObservedPlugins = 32

type PluginObservation struct {
 Slug string `json:"slug"`
 AssetPaths []string `json:"asset_paths"`
 VersionHints []string `json:"version_hints"`
}
type PluginScan struct {
 Version string `json:"version"`
 Mode string `json:"mode"`
 State string `json:"state"`
 Plugins []PluginObservation `json:"plugins"`
}
type pluginCollector struct { items map[string]*PluginObservation; limited bool }
func validPluginSlug(value string) bool {
 if len(value)<1||len(value)>200{return false}
 for _,c:=range value {if !(c>='a'&&c<='z'||c>='0'&&c<='9'||c=='-'||c=='_'){return false}}
 return value[0]!='-'&&value[0]!='_'
}
func pluginVersionHint(value string) string {
 if len(value)<1||len(value)>80||value[0]<'0'||value[0]>'9'{return ""}
 for _,c:=range value {if !(c>='a'&&c<='z'||c>='A'&&c<='Z'||c>='0'&&c<='9'||strings.ContainsRune("._+-",c)){return ""}}
 return value
}
func appendUniqueBounded(values []string,value string,maximum int) []string {
 if value==""||len(values)>=maximum{return values};for _,old:=range values{if old==value{return values}};return append(values,value)
}
func (p *pluginCollector) observe(u *url.URL) {
 if u.Scheme!="http"&&u.Scheme!="https"{return}
 lower:=strings.ToLower(u.Path);marker:="/wp-content/plugins/";index:=strings.Index(lower,marker)
 if index<0{return};rest:=lower[index+len(marker):];slash:=strings.IndexByte(rest,'/');if slash<1{return};slug:=rest[:slash]
 if !validPluginSlug(slug){return}
 path:=u.EscapedPath();if len(path)>512{return}
 item:=p.items[slug];if item==nil {if len(p.items)>=maxObservedPlugins{p.limited=true;return};item=&PluginObservation{Slug:slug,AssetPaths:[]string{},VersionHints:[]string{}};p.items[slug]=item}
 item.AssetPaths=appendUniqueBounded(item.AssetPaths,path,2)
 item.VersionHints=appendUniqueBounded(item.VersionHints,pluginVersionHint(u.Query().Get("ver")),3)
}
func (p *pluginCollector) finish(scan *PluginScan) {
 for _,item:=range p.items {sort.Strings(item.AssetPaths);sort.Strings(item.VersionHints);scan.Plugins=append(scan.Plugins,*item)}
 sort.Slice(scan.Plugins,func(i,j int)bool{return scan.Plugins[i].Slug<scan.Plugins[j].Slug})
 if p.limited {scan.State="partial"}
}

func samePluginOrigin(a,b *url.URL) bool {
 if a==nil||b==nil||a.Scheme!=b.Scheme||!strings.EqualFold(a.Hostname(),b.Hostname()){return false}
 port:=func(u *url.URL)string{if u.Port()!=""{return u.Port()};if u.Scheme=="https"{return "443"};return "80"}
 return port(a)==port(b)
}
