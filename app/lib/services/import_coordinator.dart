import 'dart:convert';
import 'package:http/http.dart' as http;

/// What one import did to a category (see the backend's `category_changes`).
enum CategoryChangeStatus { added, confirmed, changed, unchanged }

class CategoryImportChange {
  const CategoryImportChange(this.bankId, this.name, this.status);
  final String bankId;
  final String name;
  final CategoryChangeStatus status;
}

class CashbackImportResult {
  const CashbackImportResult({
    required this.created,
    required this.updated,
    required this.importedBanks,
    required this.skippedBanks,
    this.createdPartnerOffers = 0,
    this.updatedPartnerOffers = 0,
    this.categoryChanges = const [],
    this.skippedCategories = const [],
  });

  final int created;
  final int updated;
  final int importedBanks;
  final int skippedBanks;
  final int createdPartnerOffers;
  final int updatedPartnerOffers;

  /// Empty when the server predates per-category reporting.
  final List<CategoryImportChange> categoryChanges;

  /// Category names the server left out (for example an over-long name).
  final List<String> skippedCategories;

  List<CategoryImportChange> changesWith(CategoryChangeStatus status) =>
      [for (final change in categoryChanges) if (change.status == status) change];

  CashbackImportResult withPartnerOffers({required int created, required int updated}) =>
      CashbackImportResult(
        created: this.created,
        updated: this.updated,
        importedBanks: importedBanks,
        skippedBanks: skippedBanks,
        createdPartnerOffers: created,
        updatedPartnerOffers: updated,
        categoryChanges: categoryChanges,
        skippedCategories: skippedCategories,
      );

  factory CashbackImportResult.fromJson(Map<String, dynamic> json) {
    return CashbackImportResult(
      created: json['created'] as int? ?? 0,
      updated: json['updated'] as int? ?? 0,
      importedBanks: (json['imported_banks'] as List?)?.length ?? 0,
      skippedBanks: (json['skipped'] as List?)?.length ?? 0,
      createdPartnerOffers: json['created_partner_offers'] as int? ?? 0,
      updatedPartnerOffers: json['updated_partner_offers'] as int? ?? 0,
      categoryChanges: [
        for (final item in (json['category_changes'] as List?) ?? const [])
          if (item is Map<String, dynamic>)
            CategoryImportChange(
              item['bank_id']?.toString() ?? '',
              item['name']?.toString() ?? '',
              CategoryChangeStatus.values.firstWhere(
                (status) => status.name == item['status'],
                orElse: () => CategoryChangeStatus.changed,
              ),
            ),
      ],
      skippedCategories: [
        for (final item in (json['skipped_categories'] as List?) ?? const [])
          if (item is Map<String, dynamic>) item['name']?.toString() ?? '',
      ],
    );
  }
}

/// The stages of one import, in order; reported to a progress view.
enum ImportStage { categories, partnerOffers, refresh }

/// Committed stages are retained so callers can distinguish retry/refresh
/// from an import that never reached the server.
class PartialImportException implements Exception {
  const PartialImportException(this.stage, this.result, this.cause);
  final ImportStage stage;
  final CashbackImportResult result;
  final Object cause;
  @override
  String toString() => stage == ImportStage.refresh
      ? 'Импорт выполнен, но обновить данные не удалось: $cause'
      : 'Категории импортированы, но предложения сохранить не удалось: $cause';
}

class ImportCoordinator {
  const ImportCoordinator({required this.post, required this.refresh});
  final Future<http.Response> Function(String, Map<String, dynamic>) post;
  final Future<bool> Function() refresh;

  Future<Map<String, dynamic>> _post(
      String endpoint, Map<String, dynamic> body) async {
    final response = await post(endpoint, body);
    Map<String, dynamic> payload;
    try {
      payload = json.decode(response.body) as Map<String, dynamic>;
    } catch (_) {
      throw FormatException(
          'Некорректный ответ импорта (HTTP ${response.statusCode})');
    }
    if (response.statusCode != 200) {
      throw Exception(
          payload['error'] ?? 'Ошибка импорта: ${response.statusCode}');
    }
    return payload;
  }

  Future<CashbackImportResult> run(
    String contents,
    int userId, {
    void Function(ImportStage stage, CashbackImportResult? soFar)? onStage,
  }) async {
    final decoded = json.decode(contents);
    if (decoded is! Map<String, dynamic>) {
      throw const FormatException('JSON должен содержать объект импорта');
    }
    onStage?.call(ImportStage.categories, null);
    final categories = await _post('cashback/import', {
      'document': decoded,
      'user_id': userId,
    });
    var result = CashbackImportResult.fromJson(categories);
    onStage?.call(ImportStage.partnerOffers, result);
    try {
      final partners = await _post('partner-offers/import', {
        'document': decoded,
        'card_user_id': userId,
      });
      result = result.withPartnerOffers(
        created: partners['created_offers'] as int? ?? 0,
        updated: partners['updated_offers'] as int? ?? 0,
      );
    } catch (error) {
      // Best-effort refresh makes the already committed first stage visible.
      try {
        await refresh();
      } catch (_) {}
      throw PartialImportException(ImportStage.partnerOffers, result, error);
    }
    onStage?.call(ImportStage.refresh, result);
    try {
      if (!await refresh()) throw StateError('Обновление недоступно');
    } catch (error) {
      throw PartialImportException(ImportStage.refresh, result, error);
    }
    return result;
  }
}
