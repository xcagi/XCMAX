package com.modstore.service;

import com.modstore.model.CatalogItem;
import com.modstore.model.Entitlement;
import com.modstore.model.PlanTemplate;
import com.modstore.model.Purchase;
import com.modstore.model.Quota;
import com.modstore.model.User;
import com.modstore.model.UserPlan;
import com.modstore.repository.CatalogItemRepository;
import com.modstore.repository.EntitlementRepository;
import com.modstore.repository.QuotaRepository;
import com.modstore.repository.UserPlanRepository;
import com.modstore.repository.UserRepository;
import com.modstore.repository.PurchaseRepository;
import lombok.RequiredArgsConstructor;
import lombok.extern.slf4j.Slf4j;
import com.fasterxml.jackson.core.type.TypeReference;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

import java.math.BigDecimal;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.time.LocalDateTime;
import java.time.ZoneOffset;
import java.util.Comparator;
import java.util.HashMap;
import java.util.HexFormat;
import java.util.List;
import java.util.Map;
import java.util.Optional;

@Slf4j
@Service
@RequiredArgsConstructor
public class EntitlementService {
    
    private final PurchaseRepository purchaseRepository;
    private final EntitlementRepository entitlementRepository;
    private final UserPlanRepository userPlanRepository;
    private final UserRepository userRepository;
    private final QuotaRepository quotaRepository;
    private final CatalogItemRepository catalogItemRepository;
    private final ObjectMapper objectMapper = new ObjectMapper();
    
    @Transactional
    public Purchase createPurchase(User user, Long catalogId, BigDecimal amount) {
        Purchase purchase = new Purchase();
        purchase.setUser(user);
        purchase.setCatalogId(catalogId);
        purchase.setAmount(amount);
        Purchase saved = purchaseRepository.save(purchase);
        log.info("创建购买记录: userId={}, catalogId={}, amount={}", 
                user.getId(), catalogId, amount);
        return saved;
    }

    @Transactional
    public void grantCatalogEntitlement(User user, Long catalogId, String sourceOrderId) {
        if (entitlementRepository.findBySourceOrderId(sourceOrderId).isPresent()) {
            return;
        }
        String entType = "mod";
        CatalogItem item = catalogItemRepository.findById(catalogId).orElse(null);
        if (item != null && item.getArtifact() != null
                && "employee_pack".equalsIgnoreCase(item.getArtifact().trim())) {
            entType = "employee";
        }
        Entitlement entitlement = new Entitlement();
        entitlement.setUser(user);
        entitlement.setCatalogId(catalogId);
        entitlement.setEntitlementType(entType);
        entitlement.setSourceOrderId(sourceOrderId);
        entitlement.setMetadataJson("{\"source\":\"alipay\"}");
        entitlementRepository.save(entitlement);
        if ("employee".equals(entType)) {
            incrementEmployeeCountQuota(user);
        }
    }

    private void incrementEmployeeCountQuota(User user) {
        Quota quota = quotaRepository.findByUserAndQuotaType(user, "employee_count").orElseGet(() -> {
            Quota q = new Quota();
            q.setUser(user);
            q.setQuotaType("employee_count");
            q.setUsed(0);
            q.setTotal(0);
            return q;
        });
        quota.setTotal(quota.getTotal() + 1);
        quotaRepository.save(quota);
    }

    @Transactional
    public void activatePlan(User user, PlanTemplate plan, String sourceOrderId) {
        boolean accountLicense = AccountLicensePlans.isAccountLicense(plan.getId());
        userPlanRepository.findByUserAndActiveTrue(user).stream()
                .filter(row -> row.getPlan() != null)
                .filter(row -> AccountLicensePlans.isAccountLicense(row.getPlan().getId()) == accountLicense)
                .filter(row -> !accountLicense || !AccountLicensePlans.isPermanent(row.getPlan().getId()))
                .forEach(row -> {
                    row.setActive(false);
                    userPlanRepository.save(row);
                });

        UserPlan userPlan = new UserPlan();
        userPlan.setUser(user);
        userPlan.setPlan(plan);
        userPlan.setStartedAt(LocalDateTime.now());
        userPlan.setSourceOrderId(sourceOrderId);
        userPlan.setActive(true);
        AccountLicensePlans.find(plan.getId())
                .map(AccountLicensePlans.Metadata::durationDays)
                // Optional.map already discards null duration values.
                .filter(days -> days > 0)
                .ifPresent(days -> userPlan.setExpiresAt(LocalDateTime.now().plusDays(days)));
        // Unversioned ordinary orders retain Java's historical result. A missing
        // expiry is not evidence of a newly agreed 30-day contract; only the
        // immutable approved order snapshot takes activateContractedPlan below.
        userPlanRepository.save(userPlan);

        Entitlement entitlement = new Entitlement();
        entitlement.setUser(user);
        entitlement.setEntitlementType("plan");
        entitlement.setSourceOrderId(sourceOrderId);
        entitlement.setMetadataJson("{\"plan_id\":\"" + plan.getId() + "\"}");
        entitlement.setExpiresAt(userPlan.getExpiresAt());
        entitlementRepository.save(entitlement);

        if (accountLicense) {
            user.setAccountState("active");
            userRepository.save(user);
        }

        applyPlanQuotas(user, plan);
    }

    public Map<String, Object> quoteMembership(User user, PlanTemplate plan) {
        return MembershipContract.quote(user, plan, userPlanRepository.findByUserAndActiveTrue(user),
                LocalDateTime.now(ZoneOffset.UTC));
    }

    @Transactional
    public void lockMembershipOwner(User user) {
        userRepository.lockById(user.getId()).orElseThrow(() -> new IllegalStateException("membership owner missing"));
    }

    @Transactional
    public void activateContractedPlan(User user, PlanTemplate plan, String orderNo,
                                      BigDecimal amount, String snapshot) {
        Map<String, Object> contract = MembershipContract.parse(snapshot);
        if (contract == null || orderNo == null || orderNo.isBlank() || orderNo.length() > 64
                || MembershipContract.integer(contract, "user_id") != user.getId()
                || !plan.getId().equals(contract.get("plan_id"))
                || MembershipContract.integer(contract, "charged_cents") != MembershipContract.cents(amount)) {
            throw new IllegalArgumentException("membership order contract mismatch");
        }
        lockMembershipOwner(user);
        String encoded = MembershipContract.encode(contract);
        Optional<UserPlan> previous = userPlanRepository.findByUserAndSourceOrderId(user, orderNo);
        if (previous.isPresent()) {
            if (!encoded.equals(previous.get().getMembershipContractJson())) {
                throw new IllegalStateException("membership order identity conflict");
            }
            return;
        }
        LocalDateTime now = LocalDateTime.now(ZoneOffset.UTC), start = now;
        List<UserPlan> current = MembershipContract.currentPeriods(userPlanRepository.findByUserAndActiveTrue(user), now);
        String action = String.valueOf(contract.get("action"));
        long fullPrice = MembershipContract.integer(contract, "monthly_price_cents");
        long charged = MembershipContract.integer(contract, "charged_cents");
        if ("purchase".equals(action)) {
            if (!current.isEmpty() || charged != fullPrice) throw new IllegalStateException("membership purchase changed; reconciliation required");
        } else if ("renew".equals(action)) {
            if (charged != fullPrice) throw new IllegalStateException("membership renewal amount mismatch");
            for (UserPlan row : current) {
                Map<String, Object> old = MembershipContract.parse(row.getMembershipContractJson());
                if (!plan.getId().equals(row.getPlan().getId()) || old == null || row.getExpiresAt() == null
                        || MembershipContract.integer(old, "level") != MembershipContract.integer(contract, "level")) {
                    throw new IllegalStateException("membership renewal changed; reconciliation required");
                }
                if (row.getExpiresAt().isAfter(start)) start = row.getExpiresAt();
            }
        } else if ("upgrade".equals(action)) {
            if (current.size() != 1 || current.get(0).getSourceOrderId() == null
                    || !current.get(0).getSourceOrderId().equals(contract.get("previous_order_id"))) {
                throw new IllegalStateException("membership upgrade changed; reconciliation required");
            }
            UserPlan oldPeriod = current.get(0);
            Map<String, Object> old = MembershipContract.parse(oldPeriod.getMembershipContractJson());
            if (old == null || oldPeriod.getStartedAt() == null || oldPeriod.getStartedAt().isAfter(now)
                    || MembershipContract.integer(old, "level") >= MembershipContract.integer(contract, "level")
                    || charged != fullPrice - MembershipContract.integer(old, "monthly_price_cents")) {
                throw new IllegalStateException("membership upgrade contract mismatch");
            }
            oldPeriod.setActive(false);
            userPlanRepository.save(oldPeriod);
            entitlementRepository.findBySourceOrderId(oldPeriod.getSourceOrderId()).ifPresent(entitlement -> {
                if (!entitlement.getUser().getId().equals(user.getId())) throw new IllegalStateException("membership owner mismatch");
                entitlement.setActive(false); entitlementRepository.save(entitlement);
            });
        } else throw new IllegalArgumentException("unsupported membership action");
        UserPlan period = new UserPlan();
        period.setUser(user); period.setPlan(plan); period.setSourceOrderId(orderNo);
        period.setMembershipContractJson(encoded); period.setStartedAt(start);
        period.setExpiresAt(start.plusDays(30)); period.setActive(true);
        userPlanRepository.save(period);
        Entitlement entitlement = new Entitlement();
        entitlement.setUser(user); entitlement.setSourceOrderId(orderNo); entitlement.setEntitlementType("plan");
        entitlement.setMetadataJson(MembershipContract.encode(Map.of("plan_id", plan.getId(), "membership_contract", contract)));
        entitlement.setExpiresAt(period.getExpiresAt()); entitlement.setGrantedAt(now); entitlement.setActive(true);
        entitlementRepository.save(entitlement);
    }

    @Transactional(readOnly = true)
    public Map<String, Object> membershipRights(User user, UserPlan period) {
        Map<String, Object> result = new HashMap<>();
        result.put("subscription_level", null); result.put("contract_version", null);
        result.put("owner_user_id", user.getId()); result.put("source_order_id", null);
        result.put("valid_from", null); result.put("valid_until", null);
        result.put("authorization_status", period == null ? "none" : "legacy");
        if (period == null || period.getMembershipContractJson() == null || period.getMembershipContractJson().isBlank()) return result;
        result.put("authorization_status", "unverified");
        try {
            Map<String, Object> contract = MembershipContract.parse(period.getMembershipContractJson());
            LocalDateTime now = LocalDateTime.now(ZoneOffset.UTC);
            if (!period.isActive() || period.getUser() == null || !user.getId().equals(period.getUser().getId())
                    || period.getPlan() == null || !period.getPlan().getId().equals(contract.get("plan_id"))
                    || period.getSourceOrderId() == null || period.getSourceOrderId().isBlank()
                    || MembershipContract.integer(contract, "user_id") != user.getId()
                    || period.getStartedAt() == null || period.getExpiresAt() == null
                    || period.getStartedAt().isAfter(now) || !period.getExpiresAt().isAfter(now)) return result;
            Entitlement entitlement = entitlementRepository.findBySourceOrderId(period.getSourceOrderId()).orElse(null);
            if (entitlement == null || !entitlement.isActive() || entitlement.getUser() == null
                    || !user.getId().equals(entitlement.getUser().getId()) || !"plan".equals(entitlement.getEntitlementType())
                    || entitlement.getExpiresAt() == null || !entitlement.getExpiresAt().isAfter(now)) return result;
            Map<String, Object> saved = MembershipContract.object(entitlement.getMetadataJson());
            if (!contract.equals(saved.get("membership_contract")) || !period.getPlan().getId().equals(saved.get("plan_id"))) return result;
            result.put("subscription_level", MembershipContract.integer(contract, "level"));
            result.put("contract_version", MembershipContract.VERSION); result.put("authorization_status", "active");
            result.put("source_order_id", period.getSourceOrderId());
            result.put("valid_from", period.getStartedAt().toString() + "Z"); result.put("valid_until", period.getExpiresAt().toString() + "Z");
        } catch (IllegalArgumentException ex) { return result; }
        return result;
    }

    @Transactional(readOnly = true)
    public boolean hasPermanentLicense(User user) {
        return userPlanRepository.findByUserAndActiveTrue(user).stream()
                .filter(row -> row.getPlan() != null)
                .filter(row -> row.getExpiresAt() == null || row.getExpiresAt().isAfter(LocalDateTime.now()))
                .anyMatch(row -> AccountLicensePlans.isPermanent(row.getPlan().getId()));
    }

    private void applyPlanQuotas(User user, PlanTemplate plan) {
        Map<String, Integer> quotas;
        try {
            quotas = objectMapper.readValue(plan.getQuotasJson() == null ? "{}" : plan.getQuotasJson(),
                    new TypeReference<Map<String, Integer>>() {});
        } catch (Exception e) {
            log.warn("套餐配额 JSON 解析失败: planId={}", plan.getId(), e);
            return;
        }
        for (Map.Entry<String, Integer> entry : quotas.entrySet()) {
            Quota quota = quotaRepository.findByUserAndQuotaType(user, entry.getKey()).orElseGet(() -> {
                Quota q = new Quota();
                q.setUser(user);
                q.setQuotaType(entry.getKey());
                return q;
            });
            quota.setTotal(entry.getValue() == null ? 0 : entry.getValue());
            quotaRepository.save(quota);
        }
    }

    @Transactional(readOnly = true)
    public List<Entitlement> getActiveEntitlements(User user) {
        return entitlementRepository.findByUserAndActiveTrueOrderByGrantedAtDesc(user);
    }

    @Transactional(readOnly = true)
    public Optional<UserPlan> getActivePlan(User user) {
        return userPlanRepository.findByUserAndActiveTrue(user).stream()
                .filter(row -> row.getPlan() != null)
                .filter(row -> !AccountLicensePlans.isAccountLicense(row.getPlan().getId()))
                .filter(row -> row.getExpiresAt() == null || row.getExpiresAt().isAfter(LocalDateTime.now(ZoneOffset.UTC)))
                .filter(row -> row.getMembershipContractJson() == null || row.getMembershipContractJson().isBlank()
                        || (row.getStartedAt() != null && !row.getStartedAt().isAfter(LocalDateTime.now(ZoneOffset.UTC))))
                .max(Comparator.comparing(
                        UserPlan::getStartedAt,
                        Comparator.nullsFirst(Comparator.naturalOrder())));
    }

    /**
     * Return minimal, non-customer-identifying proof that a paid catalog order
     * granted the exact immutable artifact advertised by MODstore.
     */
    @Transactional(readOnly = true)
    public Map<String, Object> catalogFulfillmentEvidence(String sourceOrderId, Long catalogId) {
        Map<String, Object> result = new HashMap<>();
        result.put("verified", false);
        if (sourceOrderId == null || sourceOrderId.isBlank() || catalogId == null || catalogId <= 0) {
            result.put("reason", "invalid_order_reference");
            return result;
        }
        Optional<Entitlement> entitlementRow = entitlementRepository.findBySourceOrderId(sourceOrderId);
        if (entitlementRow.isEmpty()) {
            result.put("reason", "entitlement_missing");
            return result;
        }
        Entitlement entitlement = entitlementRow.get();
        if (!entitlement.isActive() || !catalogId.equals(entitlement.getCatalogId())) {
            result.put("reason", "entitlement_inactive_or_mismatched");
            return result;
        }
        Optional<CatalogItem> itemRow = catalogItemRepository.findById(catalogId);
        if (itemRow.isEmpty()) {
            result.put("reason", "catalog_item_missing");
            return result;
        }
        CatalogItem item = itemRow.get();
        String pkgId = item.getPkgId() == null ? "" : item.getPkgId().trim();
        String version = item.getVersion() == null ? "" : item.getVersion().trim();
        String sha256 = item.getSha256() == null ? "" : item.getSha256().trim().toLowerCase();
        if (pkgId.isEmpty() || version.isEmpty() || !sha256.matches("[0-9a-f]{64}")) {
            result.put("reason", "catalog_artifact_identity_incomplete");
            return result;
        }
        if (entitlement.getGrantedAt() == null) {
            result.put("reason", "entitlement_granted_at_missing");
            return result;
        }
        result.put("verified", true);
        result.put("reason", "verified");
        result.put("artifact_id", "catalog:" + pkgId + "@" + version);
        result.put("artifact_sha256", sha256);
        result.put("artifact_kind", item.getArtifact() == null ? "" : item.getArtifact());
        result.put("fulfilled_at", entitlement.getGrantedAt());
        result.put("entitlement_type", entitlement.getEntitlementType());
        return result;
    }

    /**
     * Return an immutable activation receipt for a paid service plan.
     *
     * The receipt hash binds the paid order, plan and persisted activation
     * timestamps.  Customer acceptance is separate: it becomes verified only
     * after a quota that belongs to the purchased plan has real usage.
     */
    @Transactional(readOnly = true)
    public Map<String, Object> planFulfillmentEvidence(String sourceOrderId, String planId) {
        Map<String, Object> result = new HashMap<>();
        result.put("verified", false);
        if (sourceOrderId == null || sourceOrderId.isBlank()
                || planId == null || planId.isBlank()) {
            result.put("reason", "invalid_order_reference");
            return result;
        }
        Optional<Entitlement> entitlementRow = entitlementRepository.findBySourceOrderId(sourceOrderId);
        if (entitlementRow.isEmpty()) {
            result.put("reason", "entitlement_missing");
            return result;
        }
        Entitlement entitlement = entitlementRow.get();
        if (!entitlement.isActive() || !"plan".equalsIgnoreCase(entitlement.getEntitlementType())
                || entitlement.getUser() == null) {
            result.put("reason", "plan_entitlement_inactive_or_mismatched");
            return result;
        }
        Optional<UserPlan> userPlanRow = userPlanRepository.findByUserAndSourceOrderId(
                entitlement.getUser(), sourceOrderId);
        if (userPlanRow.isEmpty()) {
            result.put("reason", "user_plan_missing");
            return result;
        }
        UserPlan userPlan = userPlanRow.get();
        PlanTemplate plan = userPlan.getPlan();
        if (plan == null || plan.getId() == null
                || !planId.trim().equals(plan.getId().trim())) {
            result.put("reason", "user_plan_mismatched");
            return result;
        }
        if (userPlan.getStartedAt() == null || entitlement.getGrantedAt() == null) {
            result.put("reason", "plan_activation_timestamp_missing");
            return result;
        }

        String orderDigest = sha256Hex(sourceOrderId.trim());
        String normalizedPlanId = plan.getId().trim();
        String artifactId = "service-plan:" + normalizedPlanId + "@" + orderDigest.substring(0, 16);
        String artifactDescriptor = String.join("\n",
                "service-plan-activation.v1",
                normalizedPlanId,
                sourceOrderId.trim(),
                userPlan.getStartedAt().toString(),
                entitlement.getGrantedAt().toString());

        Map<String, Integer> contractedQuotas = parseContractedQuotas(plan.getQuotasJson());
        // A later upgrade deactivates the previous UserPlan, but it does not erase
        // the paid plan's historical activation.  Keep delivery verification tied
        // to the immutable activation timestamps while refusing to attribute the
        // current plan's quota usage to a superseded plan.
        List<Quota> usedContractedQuotas = userPlan.isActive()
                ? quotaRepository.findByUser(entitlement.getUser()).stream()
                        .filter(quota -> quota.getQuotaType() != null)
                        .filter(quota -> contractedQuotas.containsKey(quota.getQuotaType()))
                        .filter(quota -> quota.getUsed() > 0)
                        .toList()
                : List.of();
        int usageCount = usedContractedQuotas.stream().mapToInt(Quota::getUsed).sum();
        LocalDateTime acceptedAt = usedContractedQuotas.stream()
                .map(Quota::getUpdatedAt)
                .filter(value -> value != null)
                .max(Comparator.naturalOrder())
                .orElse(null);
        boolean acceptanceVerified = usageCount > 0 && acceptedAt != null;

        result.put("verified", true);
        result.put("reason", userPlan.isActive() ? "verified" : "verified_historical_activation");
        result.put("artifact_id", artifactId);
        result.put("artifact_sha256", sha256Hex(artifactDescriptor));
        result.put("artifact_kind", "service_plan_activation");
        result.put("fulfilled_at", userPlan.getStartedAt());
        result.put("acceptance_verified", acceptanceVerified);
        result.put(
                "acceptance_reason",
                acceptanceVerified
                        ? "verified_plan_usage"
                        : (userPlan.isActive() ? "usage_not_observed" : "historical_plan_superseded")
        );
        result.put("accepted_at", acceptedAt);
        return result;
    }

    private Map<String, Integer> parseContractedQuotas(String rawQuotas) {
        try {
            return objectMapper.readValue(rawQuotas == null ? "{}" : rawQuotas,
                    new TypeReference<Map<String, Integer>>() {});
        } catch (Exception exc) {
            log.warn("Unable to parse plan quota contract for fulfillment evidence", exc);
            return Map.of();
        }
    }

    private static String sha256Hex(String value) {
        try {
            MessageDigest digest = MessageDigest.getInstance("SHA-256");
            return HexFormat.of().formatHex(digest.digest(value.getBytes(StandardCharsets.UTF_8)));
        } catch (NoSuchAlgorithmException exc) {
            throw new IllegalStateException("SHA-256 unavailable", exc);
        }
    }

    @Transactional(readOnly = true)
    public List<Quota> getQuotas(User user) {
        return quotaRepository.findByUser(user);
    }
    
    @Transactional
    public List<Purchase> getPurchases(User user) {
        return purchaseRepository.findByUserOrderByCreatedAtDesc(user);
    }
    
    @Transactional
    public long countPurchases(User user) {
        return purchaseRepository.countByUser(user);
    }

    @Transactional
    public void revokeOrderEntitlements(User user, String sourceOrderId) {
        entitlementRepository.findBySourceOrderId(sourceOrderId).ifPresent(entitlement -> {
            entitlement.setActive(false);
            entitlement.setExpiresAt(LocalDateTime.now());
            entitlementRepository.save(entitlement);
        });

        userPlanRepository.findByUserAndSourceOrderId(user, sourceOrderId).ifPresent(userPlan -> {
            userPlan.setActive(false);
            userPlan.setExpiresAt(LocalDateTime.now());
            userPlanRepository.save(userPlan);

            // The refunded plan should not keep granting quota after its entitlement is revoked.
            if (userPlan.getMembershipContractJson() != null && !userPlan.getMembershipContractJson().isBlank()) return;
            quotaRepository.findByUser(user).forEach(quota -> {
                quota.setTotal(Math.min(quota.getUsed(), quota.getTotal()));
                quotaRepository.save(quota);
            });
        });
    }

    @Transactional(readOnly = true)
    public boolean hasPurchasedOrActiveEntitlement(User user, Long catalogId) {
        if (user == null || catalogId == null || catalogId <= 0) {
            return false;
        }
        if (purchaseRepository.existsByUserAndCatalogId(user, catalogId)) {
            return true;
        }
        return entitlementRepository.existsByUserAndCatalogIdAndActiveTrue(user, catalogId);
    }
}
