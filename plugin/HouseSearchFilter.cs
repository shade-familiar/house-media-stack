using System.Net.Sockets;
using System.Reflection;
using System.Text.Json;
using Jellyfin.Api.Controllers;
using Jellyfin.Api.Extensions;
using Jellyfin.Data.Enums;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Mvc.Controllers;
using Microsoft.AspNetCore.Mvc.Filters;

namespace Jellyfin.Plugin.HouseSearch;

/// <summary>
/// Before a signed-in, allow-listed user's Movie/Series search runs, sends the term to the picks companion over
/// a Unix socket and waits (bounded) for its one-byte reply. A search typed inside one of the listed movie or TV
/// libraries is widened to every library that user can see. The normal action then always runs exactly once.
/// </summary>
public sealed class HouseSearchFilter : IAsyncActionFilter
{
    private const string UsersPath = "/config/picks/.search-users", LibrariesPath = "/config/picks/.search-libraries",
        SocketPath = "/config/picks/.search.sock";

    private static readonly TimeSpan Budget = TimeSpan.FromSeconds(11);

    // Arguments that make a request a scoped or unrelated lookup rather than a catalogue search.
    private static readonly string[] Scoping = ["ids", "adjacentTo", "person", "personIds", "personTypes",
        "genres", "genreIds", "studios", "studioIds", "artists", "artistIds", "albumArtistIds", "contributingArtistIds",
        "albums", "albumIds", "tags", "years", "isKids", "isNews", "isSports", "isFavorite"];

    /// <inheritdoc />
    public async Task OnActionExecutionAsync(ActionExecutingContext context, ActionExecutionDelegate next)
    {
        try
        {
            var aborted = context.HttpContext.RequestAborted;
            if (Match(context) is { } search && (await ReadIdsAsync(UsersPath, aborted)).Contains(search.User)
                && (search.Parent == Guid.Empty || (await ReadIdsAsync(LibrariesPath, aborted)).Contains(search.Parent)))
            {
                if (search.Parent != Guid.Empty)
                {
                    context.ActionArguments["parentId"] = null;
                    context.ActionArguments["recursive"] = true;
                }

                if (search.FirstPage)
                {
                    await PrimeAsync(search.User, search.Term, search.Movies, search.Series, aborted);
                }
            }
        }
        catch (Exception)
        {
            // Any failure, denial, timeout or cancellation falls through to the normal search.
        }

        await next();
    }

    private static (Guid User, string Term, bool Movies, bool Series, Guid Parent, bool FirstPage)? Match(ActionExecutingContext context)
    {
        if (context.ActionDescriptor is not ControllerActionDescriptor action || !IsSearchAction(action.MethodInfo)
            || !HttpMethods.IsGet(context.HttpContext.Request.Method) || !context.ModelState.IsValid)
        {
            return null;
        }

        var args = context.ActionArguments;
        object? Arg(string name) => args.TryGetValue(name, out var value) ? value : null;
        var principal = context.HttpContext.User;
        var userId = principal.Identity?.IsAuthenticated == true && !principal.GetIsApiKey() ? principal.GetUserId() : Guid.Empty;
        if (userId == Guid.Empty
            || (Arg("userId") is Guid asked && asked != Guid.Empty && asked != userId)
            || Arg("includeMedia") is false
            || Array.Exists(Scoping, name => IsSet(Arg(name)))
            || Arg("searchTerm") is not string raw || raw.Length > 256 || raw.Any(char.IsControl))
        {
            return null;
        }

        var term = raw.Trim();
        var include = Arg("includeItemTypes") as BaseItemKind[] ?? [];
        var exclude = Arg("excludeItemTypes") as BaseItemKind[] ?? [];
        bool Wants(BaseItemKind kind) => (include.Length == 0 || include.Contains(kind)) && !exclude.Contains(kind);
        bool movies = Wants(BaseItemKind.Movie), series = Wants(BaseItemKind.Series);
        return term.Length is >= 2 and <= 120 && (movies || series)
            ? (userId, term, movies, series, Arg("parentId") as Guid? ?? Guid.Empty, Arg("startIndex") is null or 0)
            : null;
    }

    private static bool IsSearchAction(MethodInfo method) =>
        (method.DeclaringType == typeof(ItemsController)
            && method.Name is nameof(ItemsController.GetItems) or nameof(ItemsController.GetItemsByUserIdLegacy))
        || (method.DeclaringType == typeof(SearchController) && method.Name == nameof(SearchController.GetSearchHints));

    private static bool IsSet(object? value) => value switch
    {
        null or false or "" or Array { Length: 0 } => false,
        Guid id => id != Guid.Empty,
        _ => true,
    };

    // One Guid per line. A missing file, or any line that isn't one, switches the feature off.
    private static async Task<Guid[]> ReadIdsAsync(string path, CancellationToken token)
    {
        if (!File.Exists(path))
        {
            return [];
        }

        var ids = (await File.ReadAllLinesAsync(path, token))
            .Select(line => Guid.TryParse(line, out var id) ? id : Guid.Empty).ToArray();
        return ids.Contains(Guid.Empty) ? [] : ids;
    }

    private static async Task PrimeAsync(Guid userId, string term, bool movies, bool series, CancellationToken aborted)
    {
        using var budget = CancellationTokenSource.CreateLinkedTokenSource(aborted);
        budget.CancelAfter(Budget);
        var token = budget.Token;
        byte[] line = [.. JsonSerializer.SerializeToUtf8Bytes(new { user = userId.ToString("N"), term, movies, series }), (byte)'\n'];
        using var socket = new Socket(AddressFamily.Unix, SocketType.Stream, ProtocolType.Unspecified);
        await socket.ConnectAsync(new UnixDomainSocketEndPoint(SocketPath), token);
        await using var stream = new NetworkStream(socket, ownsSocket: false);
        await stream.WriteAsync(line, token);
        _ = await stream.ReadAsync(new byte[1], token); // One reply byte, or EOF, ends the wait.
    }
}
