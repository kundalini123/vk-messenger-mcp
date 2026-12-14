using System.Text.Json;
using System.Text.Encodings.Web;
using VkBrowserClient;

sealed class UserLogin(VkClientOptions options, bool allowWindow) : IInteractiveAuthenticator
{
    int opened;
    public Task<VkSession> AuthenticateAsync(CancellationToken cancellationToken = default)
    {
        if (!allowWindow || Interlocked.Exchange(ref opened, 1) != 0)
            throw new VkAuthenticationException("login_required");
        return new PlaywrightAuthenticator(options).AuthenticateAsync(cancellationToken);
    }
}

static class Program
{
    static readonly JsonSerializerOptions Json = new() {
        Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping,
        PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower,
    };
    public static void Out(object value) => Console.WriteLine(JsonSerializer.Serialize(value, Json));
    static int Error(string reason, int? code = null)
    {
        Out(new { ok=false, error=reason, code });
        return 2;
    }
    static async Task<int> Probe(VkClient client, CancellationToken ct)
    {
        if (!Console.IsInputRedirected) return Error("invalid_peer");
        var request = JsonSerializer.Deserialize<Call>(await Console.In.ReadToEndAsync(ct), Json);
        if (request is null) return Error("invalid_peer");
        var (code, payload) = await HistoryCheck.RunAsync(request.Peer,async (peer,offset) => {
            await Task.Delay(500,ct);
            return await client.Messages.GetHistoryAsync(peer,1,offset,ct);
        });
        Out(payload);
        return code;
    }
    public static async Task<int> Main(string[] args)
    {
        if (args.Length != 1 || args[0] is not ("login" or "status" or "probe" or "logout" or "rpc")) return Error("usage");
        var mode = args[0];
        var store = new MacStore();
        using var cts = new CancellationTokenSource(TimeSpan.FromMinutes(mode=="login"?12:10));
        Console.CancelKeyPress += (_,e)=>{e.Cancel=true; cts.Cancel();};
        var ct=cts.Token;
        try
        {
            if (mode=="logout") { await store.ClearAsync(ct); Out(new {ok=true,signedIn=false}); return 0; }
            var options = new VkClientOptions {
                AuthenticatorFactory = opt => new UserLogin(opt,mode=="login"),
                InstallBrowserIfMissing = false,
                BrowserExecutablePath = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                LoginTimeout=TimeSpan.FromMinutes(10),
                LiveSdkWebBaseUrl = "about:blank",
                StatusCallback = s => {
                    if (s.StartsWith("Пройдите авторизацию")) Console.Error.WriteLine("MANUAL_LOGIN");
                    if (s.StartsWith("Вход выполнен")) Console.Error.WriteLine("WINDOW_LOGIN_COMPLETE");
                }
            };
            await using var client = new VkClient(store,options);
            await client.EnsureAuthenticatedAsync(ct);
            if (client.UserId is not > 0) return Error("account_not_verified");
            if (mode=="probe") return await Probe(client,ct);
            if (mode=="rpc") {
                if (!Console.IsInputRedirected || !Console.IsOutputRedirected) return Error("private_pipe_only");
                var request=JsonSerializer.Deserialize<Call>(await Console.In.ReadToEndAsync(ct),Json)
                    ?? throw new ArgumentException();
                var owner=client.UserId.Value;
                if (request.Owner!=0 && request.Owner!=owner) return Error("different_account");
                if (request.Op=="send") {
                    if (request.Owner!=owner) return Error("different_account");
                    var sentId=await client.DeliverAsync(request.Peer,request.Text,request.Files,request.AsDocument,
                        request.Dedupe,request.Reply,request.Source,request.Ids,ct);
                    Out(new {ok=true,owner,id=sentId}); return 0;
                }
                var data=await client.ReadAsync(request.Op,request.Peer,request.Limit,request.Offset,request.Message,request.Ids,ct);
                Out(new {ok=true,owner,data}); return 0;
            }
            Out(new {ok=true,signedIn=true,owner=client.UserId.Value}); return 0;
        }
        catch (StoreError err) {return Error("macos_keychain",err.Code);}
        catch (VkApiException err) {return Error("vk_api",err.ErrorCode);}
        catch (VkAuthenticationException) {return Error(mode=="login"?"login_incomplete":"login_required");}
        catch (VkSessionExpiredException) {return Error("expired");}
        catch (OperationCanceledException) {return Error("cancelled");}
        catch (Exception err) {return Error(err.GetType().Name);}
    }
}

internal record Call(string Op,long Peer=0,int Limit=50,int Offset=0,long Message=0,long Owner=0,
    string Text="",string[]? FilesInput=null,bool AsDocument=false,int Dedupe=0,long Reply=0,long Source=0,long[]? IdsInput=null)
{
    internal string[] Files => FilesInput ?? [];
    internal long[] Ids => IdsInput ?? [];
}
