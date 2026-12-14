using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using VkBrowserClient;

// This store owns exactly one item. No file fallback, environment or terminal secrets.
sealed class MacStore : ISessionStore
{
    const string Security = "/System/Library/Frameworks/Security.framework/Security";
    const string Core = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation";
    const int Missing = -25300;
    static readonly byte[] Service = Encoding.UTF8.GetBytes("local.vk-messenger-mcp");
    static readonly byte[] Account = Encoding.UTF8.GetBytes("vkmsg-default");

    [DllImport(Security)] static extern int SecKeychainFindGenericPassword(
        nint chain, int serviceLen, byte[] service, int userLen, byte[] user,
        out int size, out nint data, out nint item);
    [DllImport(Security)] static extern int SecKeychainAddGenericPassword(
        nint chain, int serviceLen, byte[] service, int userLen, byte[] user,
        int length, byte[] value, nint result);
    [DllImport(Security)] static extern int SecKeychainItemModifyAttributesAndData(
        nint item, nint attrs, int length, byte[] value);
    [DllImport(Security)] static extern int SecKeychainItemDelete(nint item);
    [DllImport(Security)] static extern int SecKeychainItemFreeContent(nint attrs, nint value);
    [DllImport(Core)] static extern void CFRelease(nint obj);

    static void Check(int status)
    {
        if (status != 0) throw new StoreError(status);
    }

    static T Access<T>(Func<nint,nint,int,T> run)
    {
        var status = SecKeychainFindGenericPassword(0, Service.Length, Service, Account.Length, Account,
            out var length, out var data, out var item);
        if (status == Missing) return run(0,0,0);
        Check(status);
        try { return run(item, data, length); }
        finally
        {
            if (data != 0) SecKeychainItemFreeContent(0, data);
            if (item != 0) CFRelease(item);
        }
    }

    public Task<VkSession?> LoadAsync(CancellationToken cancellationToken = default)
    {
        cancellationToken.ThrowIfCancellationRequested();
        return Task.FromResult(Access<VkSession?>((item,data,len) => {
            if (item == 0) return null;
            var stored = Marshal.PtrToStringUTF8(data,len) ?? throw new StoreError(-1);
            return VkSessionSerializer.FromBase64(stored);
        }));
    }

    public Task SaveAsync(VkSession session, CancellationToken cancellationToken = default)
    {
        cancellationToken.ThrowIfCancellationRequested();
        var value = Encoding.UTF8.GetBytes(VkSessionSerializer.ToBase64(session));
        try
        {
            Access((item,data,len) => {
                if (item == 0)
                    Check(SecKeychainAddGenericPassword(0,Service.Length,Service,Account.Length,Account,value.Length,value,0));
                else if (len != value.Length || Marshal.PtrToStringUTF8(data,len) != Encoding.UTF8.GetString(value))
                    Check(SecKeychainItemModifyAttributesAndData(item,0,value.Length,value));
                return 0;
            });
        }
        finally { CryptographicOperations.ZeroMemory(value); }
        return Task.CompletedTask;
    }

    public Task ClearAsync(CancellationToken cancellationToken = default)
    {
        cancellationToken.ThrowIfCancellationRequested();
        Access((item,_,_) => { if (item != 0) Check(SecKeychainItemDelete(item)); return 0; });
        return Task.CompletedTask;
    }
}

sealed class StoreError(int status) : Exception { public int Code => status; }
