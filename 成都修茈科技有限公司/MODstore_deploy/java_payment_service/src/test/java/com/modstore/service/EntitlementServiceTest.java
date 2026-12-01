package com.modstore.service;

import com.modstore.model.*;
import com.modstore.repository.*;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Nested;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.ExtendWith;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.mockito.*;
import org.mockito.junit.jupiter.MockitoExtension;

import java.math.BigDecimal;
import java.time.LocalDateTime;
import java.time.ZoneOffset;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Optional;

import static org.assertj.core.api.Assertions.*;
import static org.mockito.ArgumentMatchers.*;
import static org.mockito.Mockito.*;

@ExtendWith(MockitoExtension.class)
class EntitlementServiceTest {

    @Mock PurchaseRepository purchaseRepository;
    @Mock EntitlementRepository entitlementRepository;
    @Mock UserPlanRepository userPlanRepository;
    @Mock UserRepository userRepository;
    @Mock QuotaRepository quotaRepository;
    @Mock CatalogItemRepository catalogItemRepository;

    @InjectMocks EntitlementService entitlementService;

    private User user;

    @BeforeEach
    void setUp() {
        user = new User();
        user.setId(1L);
        user.setUsername("testuser");
        user.setPasswordHash("hash");
    }

    @Test
    void activeMembershipSelectionSkipsNullAndAccountLicensePlans() {
        UserPlan missingPlan = new UserPlan();
        UserPlan accountLicense = new UserPlan();
        PlanTemplate accountPlan = new PlanTemplate();
        accountPlan.setId("saas-trial-30");
        accountLicense.setPlan(accountPlan);
        UserPlan membership = new UserPlan();
        PlanTemplate membershipPlan = new PlanTemplate();
        membershipPlan.setId("plan_pro");
        membership.setPlan(membershipPlan);
        membership.setStartedAt(LocalDateTime.now());
        when(userPlanRepository.findByUserAndActiveTrue(user))
                .thenReturn(List.of(missingPlan, accountLicense, membership));

        assertThat(entitlementService.getActivePlan(user)).contains(membership);
    }

    @Test
    void catalogAndPermanentPlanNullMetadataRemainSafe() {
        when(entitlementRepository.findBySourceOrderId(anyString())).thenReturn(Optional.empty());
        when(catalogItemRepository.findById(1L)).thenReturn(Optional.empty());
        CatalogItem noArtifact = new CatalogItem();
        noArtifact.setArtifact(null);
        when(catalogItemRepository.findById(2L)).thenReturn(Optional.of(noArtifact));
        CatalogItem regular = new CatalogItem();
        regular.setArtifact("mod");
        when(catalogItemRepository.findById(3L)).thenReturn(Optional.of(regular));

        entitlementService.grantCatalogEntitlement(user, 1L, "OT-NULL-ITEM");
        entitlementService.grantCatalogEntitlement(user, 2L, "OT-NULL-ARTIFACT");
        entitlementService.grantCatalogEntitlement(user, 3L, "OT-MOD");

        PlanTemplate permanent = new PlanTemplate();
        permanent.setId("saas-permanent-starter");
        permanent.setQuotasJson("{\"ai_calls\":null}");
        UserPlan nullPlan = new UserPlan();
        UserPlan previousLicense = new UserPlan();
        previousLicense.setPlan(permanent);
        when(userPlanRepository.findByUserAndActiveTrue(user))
                .thenReturn(List.of(nullPlan, previousLicense));
        when(quotaRepository.findByUserAndQuotaType(user, "ai_calls"))
                .thenReturn(Optional.empty());

        entitlementService.activatePlan(user, permanent, "OT-PERMANENT");

        verify(userRepository).save(user);
        verify(quotaRepository).save(argThat(quota -> quota.getTotal() == 0));
    }

    @Test
    void incomingTrialOrStandardCannotRevokeHistoricalPermanentLicense() {
        PlanTemplate historical = new PlanTemplate();
        historical.setId("saas-permanent-ultra");
        UserPlan existing = new UserPlan();
        existing.setPlan(historical);
        existing.setActive(true);
        when(userPlanRepository.findByUserAndActiveTrue(user)).thenReturn(List.of(existing));
        for (String id : List.of("saas-trial-30", AccountLicensePlans.STANDARD_PLAN_ID)) {
            PlanTemplate incoming = new PlanTemplate();
            incoming.setId(id);
            incoming.setQuotasJson("{}");
            entitlementService.activatePlan(user, incoming, "OT-" + id);
        }
        assertThat(existing.isActive()).isTrue();
        assertThat(entitlementService.hasPermanentLicense(user)).isTrue();
        verify(userPlanRepository, never()).save(existing);
        verify(userPlanRepository).save(argThat(grant ->
                AccountLicensePlans.STANDARD_PLAN_ID.equals(grant.getPlan().getId())
                        && grant.getExpiresAt() == null));
    }

    @Test
    void trialLicenseReceivesPublishedThirtyDayExpiry() {
        PlanTemplate trial = new PlanTemplate();
        trial.setId("saas-trial-30");
        trial.setQuotasJson("{}");
        when(userPlanRepository.findByUserAndActiveTrue(user)).thenReturn(List.of());
        when(userPlanRepository.save(any(UserPlan.class))).thenAnswer(invocation -> invocation.getArgument(0));

        entitlementService.activatePlan(user, trial, "OT-TRIAL");

        verify(userPlanRepository).save(argThat(plan ->
                plan.getExpiresAt() != null
                        && plan.getExpiresAt().isAfter(plan.getStartedAt().plusDays(29))));
    }

    @Test
    void unversionedHistoricalOrderKeepsOriginalExpiryUntilExplicitMigration() {
        PlanTemplate plan = new PlanTemplate(); plan.setId("plan_basic"); plan.setQuotasJson("{}");
        UserPlan historical = new UserPlan(); historical.setUser(user); historical.setPlan(plan);
        historical.setStartedAt(LocalDateTime.now().minusDays(90)); historical.setExpiresAt(null);
        when(userPlanRepository.findByUserAndActiveTrue(user)).thenReturn(List.of(historical));

        entitlementService.activatePlan(user, plan, "OT-HISTORICAL-UNVERSIONED");

        assertThat(historical.getExpiresAt()).isNull();
        verify(userPlanRepository).save(argThat(row -> "OT-HISTORICAL-UNVERSIONED".equals(row.getSourceOrderId())
                && row.getExpiresAt() == null));
    }

    @Test
    void approvedLockedOrderGetsThirtyDaysDespiteLaterCatalogChanges() {
        PlanTemplate plan = new PlanTemplate(); plan.setId("test_l2"); plan.setPrice(new BigDecimal("999"));
        String snapshot = "{\"version\":\"xcagi.membership.v1\",\"approved\":true,"
                + "\"approval_ref\":\"synthetic-approval\",\"level\":2,\"monthly_price_cents\":1900,"
                + "\"period_days\":30,\"allowance_multiplier\":2,\"user_id\":1,\"plan_id\":\"test_l2\","
                + "\"action\":\"purchase\",\"charged_cents\":1900,\"previous_order_id\":\"\"}";
        when(userRepository.lockById(user.getId())).thenReturn(Optional.of(user));
        when(userPlanRepository.findByUserAndSourceOrderId(user, "OT-VERSIONED")).thenReturn(Optional.empty());
        when(userPlanRepository.findByUserAndActiveTrue(user)).thenReturn(List.of());

        entitlementService.activateContractedPlan(user, plan, "OT-VERSIONED", new BigDecimal("19"), snapshot);

        verify(userPlanRepository).save(argThat(row -> "OT-VERSIONED".equals(row.getSourceOrderId())
                && row.getExpiresAt().equals(row.getStartedAt().plusDays(30))
                && MembershipContract.integer(MembershipContract.parse(row.getMembershipContractJson()), "monthly_price_cents") == 1900));
        verify(entitlementRepository).save(argThat(row -> "OT-VERSIONED".equals(row.getSourceOrderId())
                && row.getMetadataJson().contains("xcagi.membership.v1")));
    }

    @Test
    void catalogEvidenceRejectsEveryInvalidReferenceShape() {
        assertThat(entitlementService.catalogFulfillmentEvidence(null, 1L).get("reason"))
                .isEqualTo("invalid_order_reference");
        assertThat(entitlementService.catalogFulfillmentEvidence(" ", 1L).get("reason"))
                .isEqualTo("invalid_order_reference");
        assertThat(entitlementService.catalogFulfillmentEvidence("OT", null).get("reason"))
                .isEqualTo("invalid_order_reference");
        assertThat(entitlementService.catalogFulfillmentEvidence("OT", 0L).get("reason"))
                .isEqualTo("invalid_order_reference");
    }

    @Nested
    class CreatePurchase {
        @Test
        void createsPurchaseRecord() {
            when(purchaseRepository.save(any(Purchase.class))).thenAnswer(inv -> inv.getArgument(0));

            entitlementService.createPurchase(user, 42L, new BigDecimal("29.90"));

            verify(purchaseRepository).save(argThat(p ->
                    p.getUser().equals(user) &&
                    p.getCatalogId().equals(42L) &&
                    p.getAmount().compareTo(new BigDecimal("29.90")) == 0));
        }
    }

    @Nested
    class GrantCatalogEntitlement {
        @Test
        void grantsEntitlementWhenNoDuplicate() {
            when(entitlementRepository.findBySourceOrderId("OT-1")).thenReturn(Optional.empty());
            when(entitlementRepository.save(any(Entitlement.class))).thenAnswer(inv -> inv.getArgument(0));
            CatalogItem modItem = new CatalogItem();
            modItem.setId(42L);
            modItem.setArtifact("mod");
            when(catalogItemRepository.findById(42L)).thenReturn(Optional.of(modItem));

            entitlementService.grantCatalogEntitlement(user, 42L, "OT-1");

            verify(entitlementRepository).save(argThat(e ->
                    e.getUser().equals(user) &&
                    e.getCatalogId().equals(42L) &&
                    "mod".equals(e.getEntitlementType()) &&
                    "OT-1".equals(e.getSourceOrderId())));
        }

        @Test
        void grantsEmployeeEntitlementForEmployeePackAndIncrementsQuota() {
            when(entitlementRepository.findBySourceOrderId("OT-EMP")).thenReturn(Optional.empty());
            when(entitlementRepository.save(any(Entitlement.class))).thenAnswer(inv -> inv.getArgument(0));
            CatalogItem empItem = new CatalogItem();
            empItem.setId(99L);
            empItem.setArtifact("employee_pack");
            when(catalogItemRepository.findById(99L)).thenReturn(Optional.of(empItem));
            when(quotaRepository.findByUserAndQuotaType(user, "employee_count")).thenReturn(Optional.empty());
            when(quotaRepository.save(any(Quota.class))).thenAnswer(inv -> inv.getArgument(0));

            entitlementService.grantCatalogEntitlement(user, 99L, "OT-EMP");

            verify(entitlementRepository).save(argThat(e ->
                    "employee".equals(e.getEntitlementType()) && "OT-EMP".equals(e.getSourceOrderId())));
            verify(quotaRepository).save(argThat(q ->
                    "employee_count".equals(q.getQuotaType()) && q.getTotal() == 1));
        }

        @Test
        void skipsWhenEntitlementAlreadyExists() {
            Entitlement existing = new Entitlement();
            when(entitlementRepository.findBySourceOrderId("OT-2")).thenReturn(Optional.of(existing));

            entitlementService.grantCatalogEntitlement(user, 42L, "OT-2");

            verify(entitlementRepository, never()).save(any());
        }
    }

    @Nested
    class CatalogFulfillmentEvidence {
        @Test
        void verifiesExactActiveEntitlementAndImmutableArtifact() {
            Entitlement entitlement = new Entitlement();
            entitlement.setCatalogId(42L);
            entitlement.setActive(true);
            entitlement.setEntitlementType("mod");
            entitlement.setGrantedAt(java.time.LocalDateTime.of(2026, 7, 22, 20, 5));
            CatalogItem item = new CatalogItem();
            item.setId(42L);
            item.setPkgId("customer-value-pack");
            item.setVersion("1.2.3");
            item.setSha256("a".repeat(64));
            item.setArtifact("mod");
            when(entitlementRepository.findBySourceOrderId("OT-VALUE"))
                    .thenReturn(Optional.of(entitlement));
            when(catalogItemRepository.findById(42L)).thenReturn(Optional.of(item));

            var result = entitlementService.catalogFulfillmentEvidence("OT-VALUE", 42L);

            assertThat(result.get("verified")).isEqualTo(true);
            assertThat(result.get("artifact_id"))
                    .isEqualTo("catalog:customer-value-pack@1.2.3");
            assertThat(result.get("artifact_sha256")).isEqualTo("a".repeat(64));
            assertThat(result.get("fulfilled_at"))
                    .isEqualTo(java.time.LocalDateTime.of(2026, 7, 22, 20, 5));
        }

        @Test
        void rejectsCatalogRowsWithoutImmutableArtifactHash() {
            Entitlement entitlement = new Entitlement();
            entitlement.setCatalogId(42L);
            entitlement.setActive(true);
            entitlement.setGrantedAt(java.time.LocalDateTime.now());
            CatalogItem item = new CatalogItem();
            item.setId(42L);
            item.setPkgId("unhashed-pack");
            item.setVersion("1.0.0");
            item.setSha256("");
            when(entitlementRepository.findBySourceOrderId("OT-UNHASHED"))
                    .thenReturn(Optional.of(entitlement));
            when(catalogItemRepository.findById(42L)).thenReturn(Optional.of(item));

            var result = entitlementService.catalogFulfillmentEvidence("OT-UNHASHED", 42L);

            assertThat(result.get("verified")).isEqualTo(false);
            assertThat(result.get("reason"))
                    .isEqualTo("catalog_artifact_identity_incomplete");
        }
    }

    @Nested
    class PlanFulfillmentEvidence {
        @Test
        void verifiesActivationAndSeparatesObservedUsageAcceptance() {
            LocalDateTime startedAt = LocalDateTime.of(2026, 7, 22, 20, 5);
            LocalDateTime acceptedAt = LocalDateTime.of(2026, 7, 22, 20, 30);
            PlanTemplate plan = new PlanTemplate();
            plan.setId("pro");
            plan.setQuotasJson("{\"ai_calls\":100,\"storage\":50}");
            Entitlement entitlement = new Entitlement();
            entitlement.setUser(user);
            entitlement.setActive(true);
            entitlement.setEntitlementType("plan");
            entitlement.setGrantedAt(startedAt);
            UserPlan userPlan = new UserPlan();
            userPlan.setUser(user);
            userPlan.setPlan(plan);
            userPlan.setActive(true);
            userPlan.setStartedAt(startedAt);
            Quota usedQuota = new Quota();
            usedQuota.setUser(user);
            usedQuota.setQuotaType("ai_calls");
            usedQuota.setUsed(3);
            usedQuota.setUpdatedAt(acceptedAt);
            Quota unrelatedQuota = new Quota();
            unrelatedQuota.setUser(user);
            unrelatedQuota.setQuotaType("employee_count");
            unrelatedQuota.setUsed(99);
            unrelatedQuota.setUpdatedAt(acceptedAt.plusHours(1));

            when(entitlementRepository.findBySourceOrderId("OT-PLAN-VALUE"))
                    .thenReturn(Optional.of(entitlement));
            when(userPlanRepository.findByUserAndSourceOrderId(user, "OT-PLAN-VALUE"))
                    .thenReturn(Optional.of(userPlan));
            when(quotaRepository.findByUser(user)).thenReturn(List.of(usedQuota, unrelatedQuota));

            var result = entitlementService.planFulfillmentEvidence("OT-PLAN-VALUE", "pro");

            assertThat(result.get("verified")).isEqualTo(true);
            assertThat(result.get("artifact_id").toString())
                    .startsWith("service-plan:pro@");
            assertThat(result.get("artifact_sha256").toString()).matches("[0-9a-f]{64}");
            assertThat(result.get("artifact_kind")).isEqualTo("service_plan_activation");
            assertThat(result.get("acceptance_verified")).isEqualTo(true);
            assertThat(result.get("acceptance_reason")).isEqualTo("verified_plan_usage");
            assertThat(result.get("accepted_at")).isEqualTo(acceptedAt);
        }

        @Test
        void verifiesSupersededActivationWithoutBorrowingCurrentPlanUsage() {
            LocalDateTime startedAt = LocalDateTime.of(2026, 7, 1, 9, 0);
            PlanTemplate plan = new PlanTemplate();
            plan.setId("basic");
            plan.setQuotasJson("{\"ai_calls\":10}");
            Entitlement entitlement = new Entitlement();
            entitlement.setUser(user);
            entitlement.setActive(true);
            entitlement.setEntitlementType("plan");
            entitlement.setGrantedAt(startedAt);
            UserPlan supersededPlan = new UserPlan();
            supersededPlan.setUser(user);
            supersededPlan.setPlan(plan);
            supersededPlan.setActive(false);
            supersededPlan.setStartedAt(startedAt);

            when(entitlementRepository.findBySourceOrderId("OT-BASIC-HISTORY"))
                    .thenReturn(Optional.of(entitlement));
            when(userPlanRepository.findByUserAndSourceOrderId(user, "OT-BASIC-HISTORY"))
                    .thenReturn(Optional.of(supersededPlan));

            var result = entitlementService.planFulfillmentEvidence(
                    "OT-BASIC-HISTORY", "basic");

            assertThat(result.get("verified")).isEqualTo(true);
            assertThat(result.get("reason")).isEqualTo("verified_historical_activation");
            assertThat(result.get("artifact_sha256").toString()).matches("[0-9a-f]{64}");
            assertThat(result.get("acceptance_verified")).isEqualTo(false);
            assertThat(result.get("acceptance_reason")).isEqualTo("historical_plan_superseded");
            verify(quotaRepository, never()).findByUser(user);
        }
    }

    @Nested
    class ActivatePlan {
        @Test
        void deactivatesPreviousMembershipAndActivatesNewWithoutGrantingDesktopAccess() {
            UserPlan oldPlan = new UserPlan();
            oldPlan.setActive(true);
            PlanTemplate oldTemplate = new PlanTemplate();
            oldTemplate.setId("plan_basic");
            oldPlan.setPlan(oldTemplate);
            when(userPlanRepository.findByUserAndActiveTrue(user)).thenReturn(List.of(oldPlan));
            when(userPlanRepository.save(any(UserPlan.class))).thenAnswer(inv -> inv.getArgument(0));
            when(entitlementRepository.save(any(Entitlement.class))).thenAnswer(inv -> inv.getArgument(0));

            PlanTemplate plan = new PlanTemplate();
            plan.setId("plan_pro");
            plan.setQuotasJson("{\"ai_calls\":100}");

            Quota existingQuota = new Quota();
            existingQuota.setUser(user);
            existingQuota.setQuotaType("ai_calls");
            when(quotaRepository.findByUserAndQuotaType(user, "ai_calls")).thenReturn(Optional.of(existingQuota));
            when(quotaRepository.save(any(Quota.class))).thenAnswer(inv -> inv.getArgument(0));

            entitlementService.activatePlan(user, plan, "OT-PLAN1");

            verify(userPlanRepository).save(argThat(up -> !up.isActive()));
            verify(userPlanRepository).save(argThat(up -> up.isActive() && "plan_pro".equals(up.getPlan().getId())));
            verify(entitlementRepository).save(argThat(e -> "plan".equals(e.getEntitlementType())));
            assertThat(user.getAccountState()).isEqualTo("pending_plan");
            verify(userRepository, never()).save(any());
            verify(quotaRepository).save(argThat(q -> q.getTotal() == 100));
        }

        @Test
        void accountLicenseActivatesDesktopAndPreservesMembership() {
            UserPlan membership = new UserPlan();
            membership.setActive(true);
            PlanTemplate membershipTemplate = new PlanTemplate();
            membershipTemplate.setId("plan_enterprise");
            membership.setPlan(membershipTemplate);
            when(userPlanRepository.findByUserAndActiveTrue(user)).thenReturn(List.of(membership));
            when(userPlanRepository.save(any(UserPlan.class))).thenAnswer(inv -> inv.getArgument(0));
            when(entitlementRepository.save(any(Entitlement.class))).thenAnswer(inv -> inv.getArgument(0));

            PlanTemplate license = new PlanTemplate();
            license.setId("saas-trial-30");
            license.setQuotasJson("{}");

            entitlementService.activatePlan(user, license, "OT-LICENSE1");

            assertThat(membership.isActive()).isTrue();
            verify(userPlanRepository).save(argThat(up -> up.isActive()
                    && "saas-trial-30".equals(up.getPlan().getId())
                    && up.getExpiresAt() != null));
            assertThat(user.getAccountState()).isEqualTo("active");
            verify(userRepository).save(user);
        }

        @Test
        void handlesMalformedQuotasJson() {
            when(userPlanRepository.findByUserAndActiveTrue(user)).thenReturn(List.of());
            when(userPlanRepository.save(any(UserPlan.class))).thenAnswer(inv -> inv.getArgument(0));
            when(entitlementRepository.save(any(Entitlement.class))).thenAnswer(inv -> inv.getArgument(0));

            PlanTemplate plan = new PlanTemplate();
            plan.setId("bad");
            plan.setQuotasJson("not-json");

            entitlementService.activatePlan(user, plan, "OT-PLAN2");

            verify(quotaRepository, never()).save(any());
        }

        @Test
        void handlesNullQuotasJson() {
            when(userPlanRepository.findByUserAndActiveTrue(user)).thenReturn(List.of());
            when(userPlanRepository.save(any(UserPlan.class))).thenAnswer(inv -> inv.getArgument(0));
            when(entitlementRepository.save(any(Entitlement.class))).thenAnswer(inv -> inv.getArgument(0));

            PlanTemplate plan = new PlanTemplate();
            plan.setId("null-q");
            plan.setQuotasJson(null);

            entitlementService.activatePlan(user, plan, "OT-PLAN3");

            verify(quotaRepository, never()).save(any());
        }

        @Test
        void createsNewQuotaWhenNotExists() {
            when(userPlanRepository.findByUserAndActiveTrue(user)).thenReturn(List.of());
            when(userPlanRepository.save(any(UserPlan.class))).thenAnswer(inv -> inv.getArgument(0));
            when(entitlementRepository.save(any(Entitlement.class))).thenAnswer(inv -> inv.getArgument(0));
            when(quotaRepository.findByUserAndQuotaType(user, "storage")).thenReturn(Optional.empty());
            when(quotaRepository.save(any(Quota.class))).thenAnswer(inv -> inv.getArgument(0));

            PlanTemplate plan = new PlanTemplate();
            plan.setId("storage-plan");
            plan.setQuotasJson("{\"storage\":50}");

            entitlementService.activatePlan(user, plan, "OT-PLAN4");

            verify(quotaRepository).save(argThat(q ->
                    "storage".equals(q.getQuotaType()) && q.getTotal() == 50));
        }
    }

    @Nested
    class HasPurchasedOrActiveEntitlement {
        @Test
        void returnsTrueWhenPurchased() {
            when(purchaseRepository.existsByUserAndCatalogId(user, 42L)).thenReturn(true);

            assertThat(entitlementService.hasPurchasedOrActiveEntitlement(user, 42L)).isTrue();
        }

        @Test
        void returnsTrueWhenActiveEntitlement() {
            when(purchaseRepository.existsByUserAndCatalogId(user, 42L)).thenReturn(false);
            when(entitlementRepository.existsByUserAndCatalogIdAndActiveTrue(user, 42L)).thenReturn(true);

            assertThat(entitlementService.hasPurchasedOrActiveEntitlement(user, 42L)).isTrue();
        }

        @Test
        void returnsFalseWhenNeither() {
            when(purchaseRepository.existsByUserAndCatalogId(user, 42L)).thenReturn(false);
            when(entitlementRepository.existsByUserAndCatalogIdAndActiveTrue(user, 42L)).thenReturn(false);

            assertThat(entitlementService.hasPurchasedOrActiveEntitlement(user, 42L)).isFalse();
        }

        @Test
        void returnsFalseForNullUser() {
            assertThat(entitlementService.hasPurchasedOrActiveEntitlement(null, 42L)).isFalse();
        }

        @Test
        void returnsFalseForNullCatalogId() {
            assertThat(entitlementService.hasPurchasedOrActiveEntitlement(user, null)).isFalse();
        }

        @Test
        void returnsFalseForZeroCatalogId() {
            assertThat(entitlementService.hasPurchasedOrActiveEntitlement(user, 0L)).isFalse();
        }
    }

    @Nested
    class RevokeOrderEntitlements {
        @Test
        void revokesEntitlementAndDeactivatesPlan() {
            Entitlement entitlement = new Entitlement();
            entitlement.setActive(true);
            when(entitlementRepository.findBySourceOrderId("OT-REV1")).thenReturn(Optional.of(entitlement));

            UserPlan userPlan = new UserPlan();
            userPlan.setActive(true);
            when(userPlanRepository.findByUserAndSourceOrderId(user, "OT-REV1")).thenReturn(Optional.of(userPlan));

            Quota q1 = new Quota();
            q1.setTotal(100);
            q1.setUsed(30);
            when(quotaRepository.findByUser(user)).thenReturn(java.util.List.of(q1));

            entitlementService.revokeOrderEntitlements(user, "OT-REV1");

            assertThat(entitlement.isActive()).isFalse();
            assertThat(entitlement.getExpiresAt()).isNotNull();
            assertThat(userPlan.isActive()).isFalse();
            assertThat(q1.getTotal()).isEqualTo(30);
        }

        @Test
        void noopsWhenNoEntitlementOrPlan() {
            when(entitlementRepository.findBySourceOrderId("OT-REV2")).thenReturn(Optional.empty());
            when(userPlanRepository.findByUserAndSourceOrderId(user, "OT-REV2")).thenReturn(Optional.empty());

            entitlementService.revokeOrderEntitlements(user, "OT-REV2");

            verify(entitlementRepository, never()).save(any());
            verify(userPlanRepository, never()).save(any());
        }
    }
    // Exercise the original service boundary with persisted contract fixtures.
    // Repository mocks assert published effects; PostgreSQL tests own lock/rollback evidence.
    private PlanTemplate approvedMembershipPlan(String id, int level, long monthlyCents) {
        PlanTemplate plan = new PlanTemplate();
        plan.setId(id);
        plan.setPrice(BigDecimal.valueOf(monthlyCents, 2));
        plan.setQuotasJson("{}");
        plan.setMembershipContractJson(MembershipContract.encode(approvedMembershipTerms(level, monthlyCents)));
        return plan;
    }

    private Map<String, Object> approvedMembershipTerms(int level, long monthlyCents) {
        Map<String, Object> terms = new LinkedHashMap<>();
        terms.put("version", "xcagi.membership.v1");
        terms.put("approved", true);
        terms.put("approval_ref", "synthetic-approved-terms");
        terms.put("level", level);
        terms.put("monthly_price_cents", monthlyCents);
        terms.put("period_days", 30);
        terms.put("allowance_multiplier", 2);
        return terms;
    }

    private Map<String, Object> lockedMembershipContract(
            PlanTemplate plan, int level, long monthlyCents, String action, long chargedCents,
            String previousOrderId) {
        Map<String, Object> contract = approvedMembershipTerms(level, monthlyCents);
        contract.put("user_id", user.getId());
        contract.put("plan_id", plan.getId());
        contract.put("action", action);
        contract.put("charged_cents", chargedCents);
        contract.put("previous_order_id", previousOrderId);
        return contract;
    }

    private UserPlan paidMembershipPeriod(
            PlanTemplate plan, int level, long monthlyCents, String orderNo,
            LocalDateTime start, LocalDateTime end) {
        UserPlan period = new UserPlan();
        period.setUser(user);
        period.setPlan(plan);
        period.setSourceOrderId(orderNo);
        period.setMembershipContractJson(MembershipContract.encode(
                lockedMembershipContract(plan, level, monthlyCents, "purchase", monthlyCents, "")));
        period.setStartedAt(start);
        period.setExpiresAt(end);
        period.setActive(true);
        return period;
    }

    private Entitlement paidMembershipEntitlement(UserPlan period) {
        Entitlement entitlement = new Entitlement();
        entitlement.setUser(period.getUser());
        entitlement.setEntitlementType("plan");
        entitlement.setSourceOrderId(period.getSourceOrderId());
        entitlement.setGrantedAt(period.getStartedAt());
        entitlement.setExpiresAt(period.getExpiresAt());
        entitlement.setActive(true);
        entitlement.setMetadataJson(MembershipContract.encode(Map.of(
                "plan_id", period.getPlan().getId(),
                "membership_contract", MembershipContract.parse(period.getMembershipContractJson()))));
        return entitlement;
    }

    private void assertNoMembershipWrites() {
        verify(userPlanRepository, never()).save(any(UserPlan.class));
        verify(entitlementRepository, never()).save(any(Entitlement.class));
        verifyNoInteractions(quotaRepository);
    }

    private void assertNoPublishedMembership(Map<String, Object> rights, String status) {
        assertThat(rights).containsEntry("authorization_status", status);
        assertThat(rights).containsEntry("owner_user_id", user.getId());
        assertThat(rights).containsEntry("subscription_level", null);
        assertThat(rights).containsEntry("contract_version", null);
        assertThat(rights).containsEntry("source_order_id", null);
        assertThat(rights).containsEntry("valid_from", null);
        assertThat(rights).containsEntry("valid_until", null);
    }

    @Nested
    class ContractedMembershipFulfillment {
        @Test
        void quoteUsesApprovedServerTermsAndLeavesLegacyPlanUnversioned() {
            PlanTemplate legacy = new PlanTemplate();
            legacy.setId("historical_vip");
            legacy.setPrice(new BigDecimal("99"));
            PlanTemplate approved = approvedMembershipPlan("approved_membership", 2, 1900);
            when(userPlanRepository.findByUserAndActiveTrue(user)).thenReturn(List.of());

            assertThat(entitlementService.quoteMembership(user, legacy)).isNull();
            Map<String, Object> quote = entitlementService.quoteMembership(user, approved);

            assertThat(quote).containsEntry("action", "purchase");
            assertThat(quote).containsEntry("plan_id", "approved_membership");
            assertThat(quote).containsEntry("user_id", 1L);
            assertThat(MembershipContract.integer(quote, "charged_cents")).isEqualTo(1900);
            assertThat(MembershipContract.integer(quote, "level")).isEqualTo(2);
            assertNoMembershipWrites();
        }

        @ParameterizedTest
        @ValueSource(strings = {
                "missing_contract", "blank_contract", "unapproved", "missing_order",
                "blank_order", "oversized_order", "foreign_owner", "different_plan",
                "different_payment", "negative_payment", "fractional_cent"
        })
        void inconsistentPaidOrderCannotPublishRights(String invalid) {
            PlanTemplate plan = approvedMembershipPlan("approved_membership", 2, 1900);
            Map<String, Object> contract = lockedMembershipContract(plan, 2, 1900, "purchase", 1900, "");
            String orderNo = "NEW-ORDER";
            BigDecimal amount = new BigDecimal("19");
            switch (invalid) {
                case "unapproved" -> contract.put("approved", false);
                case "missing_order" -> orderNo = null;
                case "blank_order" -> orderNo = " ";
                case "oversized_order" -> orderNo = "x".repeat(65);
                case "foreign_owner" -> contract.put("user_id", 2);
                case "different_plan" -> contract.put("plan_id", "other-plan");
                case "different_payment" -> amount = new BigDecimal("18");
                case "negative_payment" -> amount = new BigDecimal("-1");
                case "fractional_cent" -> amount = new BigDecimal("19.001");
                default -> { }
            }
            String snapshot = switch (invalid) {
                case "missing_contract" -> null;
                case "blank_contract" -> " ";
                default -> MembershipContract.encode(contract);
            };
            String paidOrder = orderNo;
            BigDecimal paidAmount = amount;

            assertThatThrownBy(() -> entitlementService.activateContractedPlan(
                    user, plan, paidOrder, paidAmount, snapshot))
                    .isInstanceOf(IllegalArgumentException.class);

            verifyNoInteractions(userRepository, userPlanRepository, entitlementRepository, quotaRepository);
        }

        @Test
        void missingOwnerCannotPublishMembership() {
            PlanTemplate plan = approvedMembershipPlan("approved_membership", 2, 1900);
            String snapshot = MembershipContract.encode(
                    lockedMembershipContract(plan, 2, 1900, "purchase", 1900, ""));

            assertThatThrownBy(() -> entitlementService.activateContractedPlan(
                    user, plan, "MISSING-OWNER", new BigDecimal("19"), snapshot))
                    .isInstanceOf(IllegalStateException.class).hasMessageContaining("owner missing");

            assertNoMembershipWrites();
            verifyNoInteractions(userPlanRepository);
        }

        @Test
        void repeatedOrderIsIdempotentAndDifferentSnapshotCannotRewriteIt() {
            PlanTemplate plan = approvedMembershipPlan("approved_membership", 2, 1900);
            LocalDateTime start = LocalDateTime.now(ZoneOffset.UTC).minusDays(1);
            UserPlan existing = paidMembershipPeriod(plan, 2, 1900, "PAID-ONCE", start, start.plusDays(30));
            String snapshot = existing.getMembershipContractJson();
            when(userRepository.lockById(user.getId())).thenReturn(Optional.of(user));
            when(userPlanRepository.findByUserAndSourceOrderId(user, "PAID-ONCE"))
                    .thenReturn(Optional.of(existing));

            entitlementService.activateContractedPlan(user, plan, "PAID-ONCE", new BigDecimal("19"), snapshot);
            Map<String, Object> replacement = new LinkedHashMap<>(MembershipContract.parse(snapshot));
            replacement.put("approval_ref", "different-approved-terms");
            assertThatThrownBy(() -> entitlementService.activateContractedPlan(
                    user, plan, "PAID-ONCE", new BigDecimal("19"), MembershipContract.encode(replacement)))
                    .isInstanceOf(IllegalStateException.class).hasMessageContaining("identity conflict");

            assertThat(existing.getMembershipContractJson()).isEqualTo(snapshot);
            assertThat(existing.getStartedAt()).isEqualTo(start);
            assertThat(existing.getExpiresAt()).isEqualTo(start.plusDays(30));
            assertNoMembershipWrites();
            verify(userPlanRepository, never()).findByUserAndActiveTrue(user);
        }

        @Test
        void firstPurchaseCannotOverwriteMembershipAcquiredBeforePaymentCallback() {
            PlanTemplate plan = approvedMembershipPlan("approved_membership", 2, 1900);
            LocalDateTime now = LocalDateTime.now(ZoneOffset.UTC);
            UserPlan existing = paidMembershipPeriod(plan, 2, 1900, "OTHER-PAID-ORDER",
                    now.minusDays(1), now.plusDays(29));
            when(userRepository.lockById(user.getId())).thenReturn(Optional.of(user));
            when(userPlanRepository.findByUserAndActiveTrue(user)).thenReturn(List.of(existing));
            String snapshot = MembershipContract.encode(
                    lockedMembershipContract(plan, 2, 1900, "purchase", 1900, ""));

            assertThatThrownBy(() -> entitlementService.activateContractedPlan(
                    user, plan, "LATE-CALLBACK", new BigDecimal("19"), snapshot))
                    .isInstanceOf(IllegalStateException.class).hasMessageContaining("purchase changed");

            assertThat(existing.isActive()).isTrue();
            assertNoMembershipWrites();
        }

        @ParameterizedTest
        @ValueSource(strings = {"purchase", "renew"})
        void purchaseAndRenewalRequireTheWholeLockedMonthlyPrice(String action) {
            PlanTemplate plan = approvedMembershipPlan("approved_membership", 2, 1900);
            String snapshot = MembershipContract.encode(
                    lockedMembershipContract(plan, 2, 1900, action, 1800, ""));
            when(userRepository.lockById(user.getId())).thenReturn(Optional.of(user));

            assertThatThrownBy(() -> entitlementService.activateContractedPlan(
                    user, plan, "UNDERPAID", new BigDecimal("18"), snapshot))
                    .isInstanceOf(IllegalStateException.class);

            assertNoMembershipWrites();
        }

        @Test
        void renewalStartsAfterTheLatestPaidPeriodAndPreservesCurrentAndPrepaidRights() {
            PlanTemplate plan = approvedMembershipPlan("approved_membership", 2, 1900);
            LocalDateTime now = LocalDateTime.now(ZoneOffset.UTC);
            UserPlan current = paidMembershipPeriod(plan, 2, 1900, "CURRENT",
                    now.minusDays(10), now.plusDays(20));
            UserPlan prepaid = paidMembershipPeriod(plan, 2, 1900, "PREPAID",
                    now.plusDays(20), now.plusDays(50));
            PlanTemplate account = new PlanTemplate();
            account.setId(AccountLicensePlans.STANDARD_PLAN_ID);
            UserPlan enterprise = new UserPlan();
            enterprise.setPlan(account);
            enterprise.setUser(user);
            when(userRepository.lockById(user.getId())).thenReturn(Optional.of(user));
            when(userPlanRepository.findByUserAndActiveTrue(user))
                    .thenReturn(List.of(prepaid, enterprise, current));
            String snapshot = MembershipContract.encode(
                    lockedMembershipContract(plan, 2, 1900, "renew", 1900, ""));

            entitlementService.activateContractedPlan(user, plan, "RENEWED", new BigDecimal("19"), snapshot);

            ArgumentCaptor<UserPlan> saved = ArgumentCaptor.forClass(UserPlan.class);
            verify(userPlanRepository).save(saved.capture());
            assertThat(saved.getValue().getSourceOrderId()).isEqualTo("RENEWED");
            assertThat(saved.getValue().getStartedAt()).isEqualTo(now.plusDays(50));
            assertThat(saved.getValue().getExpiresAt()).isEqualTo(now.plusDays(80));
            assertThat(saved.getValue().getMembershipContractJson()).isEqualTo(snapshot);
            assertThat(current.isActive()).isTrue();
            assertThat(prepaid.isActive()).isTrue();
            assertThat(enterprise.isActive()).isTrue();
            verify(entitlementRepository).save(argThat(grant ->
                    "RENEWED".equals(grant.getSourceOrderId())
                            && now.plusDays(80).equals(grant.getExpiresAt())));
            verifyNoInteractions(quotaRepository);
            verify(userRepository, never()).save(any());
        }

        @Test
        void renewalAfterExpiryStartsAtPaymentWithoutRewritingHistoricalExpiry() {
            PlanTemplate plan = approvedMembershipPlan("approved_membership", 2, 1900);
            LocalDateTime before = LocalDateTime.now(ZoneOffset.UTC);
            LocalDateTime oldExpiry = before.minusDays(2);
            UserPlan expired = paidMembershipPeriod(plan, 2, 1900, "EXPIRED",
                    oldExpiry.minusDays(30), oldExpiry);
            when(userRepository.lockById(user.getId())).thenReturn(Optional.of(user));
            when(userPlanRepository.findByUserAndActiveTrue(user)).thenReturn(List.of(expired));
            String snapshot = MembershipContract.encode(
                    lockedMembershipContract(plan, 2, 1900, "renew", 1900, ""));

            entitlementService.activateContractedPlan(user, plan, "RESTART", new BigDecimal("19"), snapshot);

            LocalDateTime after = LocalDateTime.now(ZoneOffset.UTC);
            ArgumentCaptor<UserPlan> saved = ArgumentCaptor.forClass(UserPlan.class);
            verify(userPlanRepository).save(saved.capture());
            assertThat(saved.getValue().getStartedAt()).isBetween(before, after);
            assertThat(saved.getValue().getExpiresAt())
                    .isEqualTo(saved.getValue().getStartedAt().plusDays(30));
            assertThat(expired.getExpiresAt()).isEqualTo(oldExpiry);
            verify(userPlanRepository, never()).save(expired);
        }

        @ParameterizedTest
        @ValueSource(strings = {"different_plan", "legacy_contract", "missing_expiry", "different_level"})
        void renewalRejectsChangedOrUnversionedCurrentTerms(String invalid) {
            PlanTemplate plan = approvedMembershipPlan("approved_membership", 2, 1900);
            LocalDateTime now = LocalDateTime.now(ZoneOffset.UTC);
            UserPlan current = paidMembershipPeriod(plan, 2, 1900, "CURRENT",
                    now.minusDays(1), now.plusDays(29));
            switch (invalid) {
                case "different_plan" -> current.setPlan(approvedMembershipPlan("other_same_level", 2, 1900));
                case "legacy_contract" -> current.setMembershipContractJson("");
                case "missing_expiry" -> current.setExpiresAt(null);
                case "different_level" -> current.setMembershipContractJson(MembershipContract.encode(
                        lockedMembershipContract(plan, 3, 4900, "purchase", 4900, "")));
                default -> throw new AssertionError(invalid);
            }
            when(userRepository.lockById(user.getId())).thenReturn(Optional.of(user));
            when(userPlanRepository.findByUserAndActiveTrue(user)).thenReturn(List.of(current));
            String snapshot = MembershipContract.encode(
                    lockedMembershipContract(plan, 2, 1900, "renew", 1900, ""));

            assertThatThrownBy(() -> entitlementService.activateContractedPlan(
                    user, plan, "CHANGED-RENEWAL", new BigDecimal("19"), snapshot))
                    .isInstanceOf(IllegalStateException.class).hasMessageContaining("renewal changed");

            assertThat(current.isActive()).isTrue();
            assertNoMembershipWrites();
        }

        @Test
        void upgradeChargesOnlyLockedDifferenceAndRevokesOnlyPreviousMembership() {
            PlanTemplate lower = approvedMembershipPlan("lower_membership", 2, 1900);
            PlanTemplate higher = approvedMembershipPlan("higher_membership", 3, 4900);
            LocalDateTime before = LocalDateTime.now(ZoneOffset.UTC);
            UserPlan old = paidMembershipPeriod(lower, 2, 1900, "LOWER-ORDER",
                    before.minusDays(10), before.plusDays(20));
            Entitlement oldGrant = paidMembershipEntitlement(old);
            PlanTemplate account = new PlanTemplate();
            account.setId(AccountLicensePlans.STANDARD_PLAN_ID);
            UserPlan enterprise = new UserPlan();
            enterprise.setUser(user);
            enterprise.setPlan(account);
            when(userRepository.lockById(user.getId())).thenReturn(Optional.of(user));
            when(userPlanRepository.findByUserAndActiveTrue(user)).thenReturn(List.of(enterprise, old));
            when(entitlementRepository.findBySourceOrderId("LOWER-ORDER")).thenReturn(Optional.of(oldGrant));
            String snapshot = MembershipContract.encode(
                    lockedMembershipContract(higher, 3, 4900, "upgrade", 3000, "LOWER-ORDER"));

            entitlementService.activateContractedPlan(user, higher, "UPGRADED", new BigDecimal("30"), snapshot);

            LocalDateTime after = LocalDateTime.now(ZoneOffset.UTC);
            assertThat(old.isActive()).isFalse();
            assertThat(oldGrant.isActive()).isFalse();
            assertThat(old.getExpiresAt()).isEqualTo(before.plusDays(20));
            assertThat(enterprise.isActive()).isTrue();
            ArgumentCaptor<UserPlan> saved = ArgumentCaptor.forClass(UserPlan.class);
            verify(userPlanRepository, times(2)).save(saved.capture());
            UserPlan upgraded = saved.getAllValues().stream()
                    .filter(row -> "UPGRADED".equals(row.getSourceOrderId())).findFirst().orElseThrow();
            assertThat(upgraded.getStartedAt()).isBetween(before, after);
            assertThat(upgraded.getExpiresAt()).isEqualTo(upgraded.getStartedAt().plusDays(30));
            assertThat(upgraded.getMembershipContractJson()).isEqualTo(snapshot);
            verify(entitlementRepository).save(oldGrant);
            verify(entitlementRepository).save(argThat(grant ->
                    "UPGRADED".equals(grant.getSourceOrderId())
                            && upgraded.getExpiresAt().equals(grant.getExpiresAt())));
            verifyNoInteractions(quotaRepository);
            verify(userRepository, never()).save(any());
        }

        @ParameterizedTest
        @ValueSource(strings = {
                "missing_period", "prepaid_period", "missing_source", "different_source",
                "legacy_contract", "missing_start", "future_start", "same_level", "wrong_difference"
        })
        void upgradeRejectsStalePaymentAndUnsettledHistory(String invalid) {
            PlanTemplate lower = approvedMembershipPlan("lower_membership", 2, 1900);
            PlanTemplate higher = approvedMembershipPlan("higher_membership", 3, 4900);
            LocalDateTime now = LocalDateTime.now(ZoneOffset.UTC);
            UserPlan old = paidMembershipPeriod(lower, 2, 1900, "LOWER-ORDER",
                    now.minusDays(10), now.plusDays(20));
            List<UserPlan> current = new ArrayList<>(List.of(old));
            long charged = 3000;
            switch (invalid) {
                case "missing_period" -> current.clear();
                case "prepaid_period" -> current.add(paidMembershipPeriod(lower, 2, 1900, "PREPAID",
                        now.plusDays(20), now.plusDays(50)));
                case "missing_source" -> old.setSourceOrderId(null);
                case "different_source" -> old.setSourceOrderId("REPLACED-ORDER");
                case "legacy_contract" -> old.setMembershipContractJson("");
                case "missing_start" -> old.setStartedAt(null);
                case "future_start" -> old.setStartedAt(now.plusDays(1));
                case "same_level" -> old.setMembershipContractJson(MembershipContract.encode(
                        lockedMembershipContract(lower, 3, 1900, "purchase", 1900, "")));
                case "wrong_difference" -> charged = 2900;
                default -> throw new AssertionError(invalid);
            }
            when(userRepository.lockById(user.getId())).thenReturn(Optional.of(user));
            when(userPlanRepository.findByUserAndActiveTrue(user)).thenReturn(current);
            String snapshot = MembershipContract.encode(
                    lockedMembershipContract(higher, 3, 4900, "upgrade", charged, "LOWER-ORDER"));
            BigDecimal amount = BigDecimal.valueOf(charged, 2);

            assertThatThrownBy(() -> entitlementService.activateContractedPlan(
                    user, higher, "STALE-UPGRADE", amount, snapshot))
                    .isInstanceOf(IllegalStateException.class).hasMessageContaining("membership upgrade");

            assertThat(old.isActive()).isTrue();
            assertNoMembershipWrites();
        }

        @Test
        void upgradeCannotPublishNewRightsForAnotherOwnersSourceEntitlement() {
            PlanTemplate lower = approvedMembershipPlan("lower_membership", 2, 1900);
            PlanTemplate higher = approvedMembershipPlan("higher_membership", 3, 4900);
            LocalDateTime now = LocalDateTime.now(ZoneOffset.UTC);
            UserPlan old = paidMembershipPeriod(lower, 2, 1900, "LOWER-ORDER",
                    now.minusDays(1), now.plusDays(29));
            Entitlement wrongOwner = paidMembershipEntitlement(old);
            User other = new User();
            other.setId(2L);
            wrongOwner.setUser(other);
            when(userRepository.lockById(user.getId())).thenReturn(Optional.of(user));
            when(userPlanRepository.findByUserAndActiveTrue(user)).thenReturn(List.of(old));
            when(entitlementRepository.findBySourceOrderId("LOWER-ORDER")).thenReturn(Optional.of(wrongOwner));
            String snapshot = MembershipContract.encode(
                    lockedMembershipContract(higher, 3, 4900, "upgrade", 3000, "LOWER-ORDER"));

            assertThatThrownBy(() -> entitlementService.activateContractedPlan(
                    user, higher, "FOREIGN-UPGRADE", new BigDecimal("30"), snapshot))
                    .isInstanceOf(IllegalStateException.class).hasMessageContaining("owner mismatch");

            verify(userPlanRepository, never()).save(argThat(row -> "FOREIGN-UPGRADE".equals(row.getSourceOrderId())));
            verify(entitlementRepository, never()).save(any());
            assertThat(wrongOwner.isActive()).isTrue();
            // In-memory mutations are not transaction rollback evidence.
            // The thrown exception must reach the original transactional caller.
        }

        @Test
        void unsupportedLockedActionCannotPublishMembership() {
            PlanTemplate plan = approvedMembershipPlan("approved_membership", 2, 1900);
            String snapshot = MembershipContract.encode(
                    lockedMembershipContract(plan, 2, 1900, "downgrade", 1900, ""));
            when(userRepository.lockById(user.getId())).thenReturn(Optional.of(user));

            assertThatThrownBy(() -> entitlementService.activateContractedPlan(
                    user, plan, "UNSUPPORTED", new BigDecimal("19"), snapshot))
                    .isInstanceOf(IllegalArgumentException.class).hasMessageContaining("unsupported");

            assertNoMembershipWrites();
        }
    }

    @Nested
    class MembershipAuthorizationProjection {
        @Test
        void activeRightsUseLockedContractAndExactOwnerOrderAndUtcWindow() {
            PlanTemplate plan = approvedMembershipPlan("no_level_in_name", 2, 1900);
            LocalDateTime start = LocalDateTime.now(ZoneOffset.UTC).minusDays(1);
            UserPlan period = paidMembershipPeriod(plan, 2, 1900, "PAID-ACTIVE", start, start.plusDays(30));
            Entitlement grant = paidMembershipEntitlement(period);
            plan.setPrice(new BigDecimal("999"));
            plan.setMembershipContractJson(MembershipContract.encode(approvedMembershipTerms(6, 99900)));
            when(entitlementRepository.findBySourceOrderId("PAID-ACTIVE")).thenReturn(Optional.of(grant));

            Map<String, Object> rights = entitlementService.membershipRights(user, period);

            assertThat(rights).containsEntry("authorization_status", "active");
            assertThat(rights).containsEntry("subscription_level", 2L);
            assertThat(rights).containsEntry("contract_version", "xcagi.membership.v1");
            assertThat(rights).containsEntry("owner_user_id", 1L);
            assertThat(rights).containsEntry("source_order_id", "PAID-ACTIVE");
            assertThat(rights).containsEntry("valid_from", start.toString() + "Z");
            assertThat(rights).containsEntry("valid_until", start.plusDays(30).toString() + "Z");
            assertNoMembershipWrites();
        }

        @ParameterizedTest
        @ValueSource(strings = {"no_period", "missing_contract", "blank_contract"})
        void absentOrLegacyContractDoesNotInventMembershipLevel(String kind) {
            PlanTemplate plan = approvedMembershipPlan("approved_membership", 2, 1900);
            LocalDateTime now = LocalDateTime.now(ZoneOffset.UTC);
            UserPlan period = paidMembershipPeriod(plan, 2, 1900, "OLD",
                    now.minusDays(90), null);
            switch (kind) {
                case "no_period" -> period = null;
                case "missing_contract" -> period.setMembershipContractJson(null);
                case "blank_contract" -> period.setMembershipContractJson(" ");
                default -> throw new AssertionError(kind);
            }

            Map<String, Object> rights = entitlementService.membershipRights(user, period);

            assertNoPublishedMembership(rights, "no_period".equals(kind) ? "none" : "legacy");
            verifyNoInteractions(entitlementRepository, userPlanRepository, userRepository, quotaRepository);
        }

        @ParameterizedTest
        @ValueSource(strings = {
                "revoked", "missing_owner", "foreign_owner", "missing_plan", "different_plan",
                "missing_source", "blank_source", "contract_owner", "missing_start", "missing_expiry",
                "not_started", "expired", "unapproved", "broken_json"
        })
        void invalidPeriodCannotGrantForeignExpiredOrUnverifiedRights(String invalid) {
            PlanTemplate plan = approvedMembershipPlan("approved_membership", 2, 1900);
            LocalDateTime now = LocalDateTime.now(ZoneOffset.UTC);
            UserPlan period = paidMembershipPeriod(plan, 2, 1900, "PAID",
                    now.minusDays(1), now.plusDays(29));
            User other = new User();
            other.setId(2L);
            switch (invalid) {
                case "revoked" -> period.setActive(false);
                case "missing_owner" -> period.setUser(null);
                case "foreign_owner" -> period.setUser(other);
                case "missing_plan" -> period.setPlan(null);
                case "different_plan" -> period.setPlan(approvedMembershipPlan("unrelated", 2, 1900));
                case "missing_source" -> period.setSourceOrderId(null);
                case "blank_source" -> period.setSourceOrderId(" ");
                case "contract_owner" -> {
                    Map<String, Object> contract = new LinkedHashMap<>(
                            MembershipContract.parse(period.getMembershipContractJson()));
                    contract.put("user_id", 2);
                    period.setMembershipContractJson(MembershipContract.encode(contract));
                }
                case "missing_start" -> period.setStartedAt(null);
                case "missing_expiry" -> period.setExpiresAt(null);
                case "not_started" -> period.setStartedAt(now.plusDays(1));
                case "expired" -> period.setExpiresAt(now.minusSeconds(1));
                case "unapproved" -> period.setMembershipContractJson("{}");
                case "broken_json" -> period.setMembershipContractJson("{");
                default -> throw new AssertionError(invalid);
            }

            Map<String, Object> rights = entitlementService.membershipRights(user, period);

            assertNoPublishedMembership(rights, "unverified");
            verifyNoInteractions(entitlementRepository, userPlanRepository, userRepository, quotaRepository);
        }

        @ParameterizedTest
        @ValueSource(strings = {
                "missing", "revoked", "missing_owner", "foreign_owner", "wrong_type",
                "missing_expiry", "expired", "different_contract", "different_plan", "broken_metadata"
        })
        void invalidEntitlementCannotTurnPaidPeriodIntoActiveRights(String invalid) {
            PlanTemplate plan = approvedMembershipPlan("approved_membership", 2, 1900);
            LocalDateTime now = LocalDateTime.now(ZoneOffset.UTC);
            UserPlan period = paidMembershipPeriod(plan, 2, 1900, "PAID",
                    now.minusDays(1), now.plusDays(29));
            Entitlement grant = paidMembershipEntitlement(period);
            User other = new User();
            other.setId(2L);
            switch (invalid) {
                case "revoked" -> grant.setActive(false);
                case "missing_owner" -> grant.setUser(null);
                case "foreign_owner" -> grant.setUser(other);
                case "wrong_type" -> grant.setEntitlementType("mod");
                case "missing_expiry" -> grant.setExpiresAt(null);
                case "expired" -> grant.setExpiresAt(now.minusSeconds(1));
                case "different_contract" -> grant.setMetadataJson(MembershipContract.encode(Map.of(
                        "plan_id", plan.getId(), "membership_contract",
                        lockedMembershipContract(plan, 3, 4900, "purchase", 4900, ""))));
                case "different_plan" -> grant.setMetadataJson(MembershipContract.encode(Map.of(
                        "plan_id", "unrelated", "membership_contract",
                        MembershipContract.parse(period.getMembershipContractJson()))));
                case "broken_metadata" -> grant.setMetadataJson("{");
                default -> { }
            }
            when(entitlementRepository.findBySourceOrderId("PAID"))
                    .thenReturn("missing".equals(invalid) ? Optional.empty() : Optional.of(grant));

            Map<String, Object> rights = entitlementService.membershipRights(user, period);

            assertNoPublishedMembership(rights, "unverified");
            assertNoMembershipWrites();
        }

        @Test
        void refundRevokesContractRightsWithoutErasingUnrelatedQuotas() {
            PlanTemplate plan = approvedMembershipPlan("approved_membership", 2, 1900);
            LocalDateTime before = LocalDateTime.now(ZoneOffset.UTC);
            UserPlan period = paidMembershipPeriod(plan, 2, 1900, "REFUNDED",
                    before.minusDays(1), before.plusDays(29));
            Entitlement grant = paidMembershipEntitlement(period);
            when(entitlementRepository.findBySourceOrderId("REFUNDED")).thenReturn(Optional.of(grant));
            when(userPlanRepository.findByUserAndSourceOrderId(user, "REFUNDED")).thenReturn(Optional.of(period));
            assertThat(entitlementService.membershipRights(user, period))
                    .containsEntry("authorization_status", "active");

            LocalDateTime beforeRevocation = LocalDateTime.now();
            entitlementService.revokeOrderEntitlements(user, "REFUNDED");

            LocalDateTime afterRevocation = LocalDateTime.now();
            assertThat(period.isActive()).isFalse();
            assertThat(grant.isActive()).isFalse();
            assertThat(period.getExpiresAt()).isBetween(beforeRevocation, afterRevocation);
            assertThat(grant.getExpiresAt()).isBetween(beforeRevocation, afterRevocation);
            assertNoPublishedMembership(entitlementService.membershipRights(user, period), "unverified");
            verify(userPlanRepository).save(period);
            verify(entitlementRepository).save(grant);
            verifyNoInteractions(quotaRepository);
        }

        @Test
        void activeSelectionDoesNotStartPrepaidPeriodsOrEraseUnversionedHistory() {
            PlanTemplate plan = approvedMembershipPlan("approved_membership", 2, 1900);
            LocalDateTime now = LocalDateTime.now(ZoneOffset.UTC);
            UserPlan active = paidMembershipPeriod(plan, 2, 1900, "ACTIVE", now.minusDays(1), now.plusDays(29));
            UserPlan future = paidMembershipPeriod(plan, 2, 1900, "FUTURE", now.plusDays(29), now.plusDays(59));
            UserPlan expired = paidMembershipPeriod(plan, 2, 1900, "EXPIRED", now.minusDays(60), now.minusDays(30));
            UserPlan missingStart = paidMembershipPeriod(plan, 2, 1900, "NO-START", null, now.plusDays(60));
            UserPlan legacy = paidMembershipPeriod(plan, 2, 1900, "HISTORICAL", now.minusDays(90), null);
            legacy.setMembershipContractJson(null);
            when(userPlanRepository.findByUserAndActiveTrue(user))
                    .thenReturn(List.of(future, expired, missingStart, legacy, active),
                            List.of(future, expired, missingStart, legacy));

            assertThat(entitlementService.getActivePlan(user)).contains(active);
            assertThat(entitlementService.getActivePlan(user)).contains(legacy);

            assertThat(legacy.getExpiresAt()).isNull();
            assertNoMembershipWrites();
        }

        @Test
        void permanentLicenseCheckRejectsExpiredRowsAndDoesNotBorrowMembershipRights() {
            LocalDateTime now = LocalDateTime.now(ZoneOffset.UTC);
            PlanTemplate account = new PlanTemplate();
            account.setId(AccountLicensePlans.STANDARD_PLAN_ID);
            UserPlan expired = new UserPlan();
            expired.setPlan(account);
            expired.setExpiresAt(now.minusDays(1));
            UserPlan valid = new UserPlan();
            valid.setPlan(account);
            valid.setExpiresAt(now.plusDays(1));
            UserPlan missingPlan = new UserPlan();
            UserPlan membership = paidMembershipPeriod(
                    approvedMembershipPlan("approved_membership", 6, 9900), 6, 9900, "MEMBER",
                    now.minusDays(1), now.plusDays(29));
            when(userPlanRepository.findByUserAndActiveTrue(user))
                    .thenReturn(List.of(missingPlan, expired, membership), List.of(valid));

            assertThat(entitlementService.hasPermanentLicense(user)).isFalse();
            assertThat(entitlementService.hasPermanentLicense(user)).isTrue();
        }
    }

}
