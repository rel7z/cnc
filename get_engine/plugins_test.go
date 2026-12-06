package main

import (
 "context"
 "fmt"
 "net/http"
 "net/http/httptest"
 "net"
 "sync/atomic"
 "time"
 "strings"
 "testing"
)

func TestPluginEvidenceAfterGeneratorAndDedup(t *testing.T){
 body:=`<meta name="generator" content="WordPress 6.8"><script src="/wp-content/plugins/elementor/assets/front.js?ver=3.2.1"></script><link rel="stylesheet" href="/wp-content/plugins/elementor/assets/front.css?ver=3.2.1"><script src="/blog/wp-content/plugins/woocommerce/a.js?ver=10.0"></script>`
 cms,_,err:=analyzeWordPress(strings.NewReader(body),"text/html","example.org","https://example.org/",65536)
 if err!=nil||cms.Verdict!="verified"||len(cms.PluginScan.Plugins)!=2||cms.PluginScan.State!="complete"{t.Fatalf("%+v %v",cms.PluginScan,err)}
 first:=cms.PluginScan.Plugins[0];if first.Slug!="elementor"||len(first.AssetPaths)!=2||len(first.VersionHints)!=1||first.VersionHints[0]!="3.2.1"{t.Fatalf("%+v",first)}
}
func TestPluginEvidenceScopeAndFalsePositives(t *testing.T){
 cases:=[]struct{name,body,final string;want int;state string}{
 {"external CDN",`<script src="https://cdn.other.org/wp-content/plugins/foo/a.js"></script>`,"https://example.org/",0,"complete"},
 {"external port",`<script src="https://example.org:8443/wp-content/plugins/foo/a.js"></script>`,"https://example.org/",0,"complete"},
 {"cross-host redirect",`<script src="/wp-content/plugins/foo/a.js"></script>`,"https://other.org/",0,"cross_host"},
 {"comment and inline",`<!-- <script src="/wp-content/plugins/foo/a.js"> --><script>let x="/wp-content/plugins/bar/a.js"</script>`,"https://example.org/",0,"complete"},
 {"external base",`<base href="https://cdn.other.org/"><script src="wp-content/plugins/foo/a.js"></script>`,"https://example.org/",0,"complete"},
 {"plugin link only",`<a href="/wp-content/plugins/foo/readme.txt">plugin</a>`,"https://example.org/",0,"complete"},
 {"encoded slug",`<script src="/wp-content/plugins/%66oo/a.js?ver=6.8"></script>`,"https://example.org/",1,"complete"},
 {"secret-like ver",`<script src="/wp-content/plugins/foo/a.js?ver=secret&token=private"></script>`,"https://example.org/",1,"complete"},
 }
 for _,c:=range cases{t.Run(c.name,func(t *testing.T){cms,_,err:=analyzeWordPress(strings.NewReader(c.body),"text/html","example.org",c.final,65536);if err!=nil||len(cms.PluginScan.Plugins)!=c.want||cms.PluginScan.State!=c.state{t.Fatalf("%+v %v",cms.PluginScan,err)};for _,p:=range cms.PluginScan.Plugins{for _,path:=range p.AssetPaths{if strings.Contains(path,"token="){t.Fatal("query leaked")}}}})}
}
func TestPluginEvidenceBoundsAndUnsupported(t *testing.T){
 body:="";for i:=0;i<40;i++{body+=fmt.Sprintf(`<script src="/wp-content/plugins/plugin%d/a.js"></script>`,i)}
 cms,_,err:=analyzeWordPress(strings.NewReader(body),"text/html","example.org","https://example.org/",65536)
 if err!=nil||len(cms.PluginScan.Plugins)!=32||cms.PluginScan.State!="partial"{t.Fatalf("%+v",cms.PluginScan)}
 cms,_,_=analyzeWordPress(strings.NewReader(body),"application/json","example.org","https://example.org/",65536);if len(cms.PluginScan.Plugins)!=0||cms.PluginScan.State!="unsupported"{t.Fatal("non-HTML detected plugins")}
 cms,n,_:=analyzeWordPress(strings.NewReader(body),"text/html","example.org","https://example.org/",100);if n>101||cms.PluginScan.State!="partial"{t.Fatal("body budget not enforced")}
}
func TestPluginsTravelWithSingleFetch(t *testing.T){
 var calls atomic.Int32
 server:=httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter,r *http.Request){calls.Add(1);w.Header().Set("Content-Type","text/html");fmt.Fprint(w,`<meta name="generator" content="WordPress"><script src="/wp-content/plugins/hello/a.js?ver=1.2"></script>`)}));defer server.Close()
 transport:=server.Client().Transport.(*http.Transport).Clone();transport.TLSClientConfig=transport.TLSClientConfig.Clone();transport.TLSClientConfig.ServerName="example.com"
 dialer:=net.Dialer{Timeout:time.Second};transport.DialContext=func(ctx context.Context,network,address string)(net.Conn,error){return dialer.DialContext(ctx,"tcp",server.Listener.Addr().String())};defer transport.CloseIdleConnections()
 f:=&Fetcher{client:&http.Client{Transport:transport},Timeout:time.Second,MaxBytes:65536}
 result:=f.Fetch(context.Background(),"fixture.bench.invalid");if calls.Load()!=1||result.PluginScan==nil||len(result.PluginScan.Plugins)!=1{t.Fatalf("calls=%d scan=%+v",calls.Load(),result.PluginScan)}
}
